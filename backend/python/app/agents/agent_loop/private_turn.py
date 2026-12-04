"""The agent loop's side of a Private-mode chat turn: the profile the turn was built with, the earlier turns it
replays, and the records it showed this asker.

The route puts the turn's `ChatProfile` in the tool state (`PROFILE_STATE_KEY`); with none there the turn is a
cloud turn and nothing here changes it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final

from app.agents.chat_modes.private_mode import CLOUD_PROFILE, ChatProfile

if TYPE_CHECKING:
    from app.agent_loop_lib.agent import Agent
    from app.agents.agent_loop.context import AgentContext

logger = logging.getLogger(__name__)

PROFILE_STATE_KEY: Final = "chat_profile"
# This turn's passages (`evidence.ShownPassage`).
SHOWN_STATE_KEY: Final = "private_evidence"


def turn_profile(context: AgentContext | Any) -> ChatProfile:  # noqa: ANN401 - an AgentContext or a stand-in
    state = getattr(context, "tool_state", None) or {}
    profile = state.get(PROFILE_STATE_KEY) if isinstance(state, dict) else None
    return profile if isinstance(profile, ChatProfile) else CLOUD_PROFILE


def shown_record_ids(context: AgentContext | Any) -> frozenset[str]:  # noqa: ANN401
    """The records shown to this asker in this turn: what a tool call the model wrote as text may name."""
    state = getattr(context, "tool_state", None) or {}
    ids: set[str] = set()
    for unit in state.get("final_results") or ():
        record_id = ((unit or {}).get("metadata") or {}).get("recordId")
        if record_id:
            ids.add(str(record_id))
    for record in (state.get("virtual_record_id_to_result") or {}).values():
        if isinstance(record, dict) and record.get("id"):
            ids.add(str(record["id"]))
    return frozenset(ids)


async def seed_private_history(agent: Agent, context: AgentContext, profile: ChatProfile) -> int:
    """Seeds the agent with the earlier turns as a Private mode replays them: questions and answers only
    (`private_history`)."""
    from app.agent_loop_lib.context.manager import ContextManager
    from app.agents.chat_modes.private_history import private_history_messages

    messages = private_history_messages(
        context.previous_conversations or [],
        history_tokens=profile.budget.history_tokens, history_low_tokens=profile.budget.history_low_tokens,
    )
    manager = ContextManager()
    for message in messages:
        await manager.add(message)
    agent.seed_context(manager)
    logger.info(
        "history_seeded.private",
        extra={"run_id": context.run_id, "rows": len(context.previous_conversations or []), "messages": len(messages)},
    )
    return len(messages)


__all__ = ["PROFILE_STATE_KEY", "SHOWN_STATE_KEY", "seed_private_history", "shown_record_ids", "turn_profile"]

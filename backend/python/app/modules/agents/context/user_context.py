"""User-context prompt formatter, extracted from
`modules/agents/qna/nodes.py` (Phase 0 of the agent-loop migration).
"""


from __future__ import annotations

from app.modules.agents.qna.chat_state import ChatState


def _format_user_context(state: ChatState, *, with_email: bool = True) -> str:
    """Format user information for planner. `with_email=False` leaves the address out."""
    if state.get("send_user_info", True) is False:
        return ""

    user_info = state.get("user_info") or {}
    org_info = state.get("org_info") or {}

    user_email = (state.get("user_email") or user_info.get("userEmail") or user_info.get("email") or "") if with_email else ""
    user_name = (
        user_info.get("fullName") or
        user_info.get("name") or
        user_info.get("displayName") or
        (f"{user_info.get('firstName', '')} {user_info.get('lastName', '')}".strip()
         if user_info.get("firstName") or user_info.get("lastName") else "")
    )

    if not user_email and not user_name:
        return ""

    parts = ["## Current User Information", ""]

    if user_name:
        parts.append(f"- **Name**: {user_name}")
    if user_email:
        parts.append(f"- **Email**: {user_email}")

    if org_info.get("name"):
        parts.append(f"- **Organization**: {org_info['name']}")

    instructions = str(user_info.get("personalInstructions") or "").strip()
    if instructions:
        # The person's own words: a preference, below the system, agent and project instructions.
        parts += [
            "",
            "## The User's Personal Instructions",
            "",
            "The user wrote these about how they want answers. Follow them unless they conflict with the "
            "instructions above or the agent's or project's instructions, which win.",
            "",
            instructions,
        ]

    return "\n".join(parts)


"""User-context prompt formatter, extracted from
`modules/agents/qna/nodes.py` (Phase 0 of the agent-loop migration).
"""


from __future__ import annotations

from app.modules.agents.qna.chat_state import ChatState


def _user_role(user_info: dict) -> str:
    """The job title from the person's profile (``designation``), or ''."""
    role = user_info.get("designation")
    if not isinstance(role, str):
        return ""
    # Free text from the profile: one line, short, so it cannot open sections of its own in the prompt.
    return " ".join(role.split())[:200]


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
    user_role = _user_role(user_info)
    if user_role:
        parts.append(f"- **Role**: {user_role}")
    if user_email:
        parts.append(f"- **Email**: {user_email}")

    if org_info.get("name"):
        parts.append(f"- **Organization**: {org_info['name']}")

    return "\n".join(parts)


"""A Slack conversation's kind and sharing, as the record query reads them from the channel group.

Both Slack connectors call these, so a channel reads the same whichever one stored it. The flags are those of the
conversation object (https://docs.slack.dev/reference/objects/conversation-object, read 2026-12-30).
"""

from __future__ import annotations

from typing import Any

DM, GROUP_DM, PRIVATE, PUBLIC = "DM", "GROUP_DM", "PRIVATE", "PUBLIC"
CHANNEL_TYPES = (PUBLIC, PRIVATE, DM, GROUP_DM)
EXTERNAL, ORG, NONE = "EXTERNAL", "ORG", "NONE"
CHANNEL_SHARINGS = (EXTERNAL, ORG, NONE)


def channel_type(conversation: dict[str, Any]) -> str | None:
    """None when the object does not say: a conversation that states no kind is not "public"."""
    # A DM and a group DM are private too, so the DM flags are read first. A private channel made before March 2021
    # says is_group instead of is_channel, and is_private either way.
    if conversation.get("is_im") is True:
        return DM
    if conversation.get("is_mpim") is True:
        return GROUP_DM
    if conversation.get("is_private") is True:
        return PRIVATE
    if conversation.get("is_private") is False or conversation.get("is_channel") is True:
        return PUBLIC
    return None


def channel_sharing(conversation: dict[str, Any]) -> str | None:
    """None when the object does not say: a channel stated as shared in no way we can name is not "not shared"."""
    # A pending outside share awaits approval; Slack: "Best to treat it as if it were a shared channel, even if it
    # traverses only one workspace" (conversation-object, read 2027-01-02).
    if conversation.get("is_ext_shared") is True or conversation.get("is_pending_ext_shared") is True:
        return EXTERNAL
    if conversation.get("is_org_shared") is True:
        return ORG
    if conversation.get("is_shared") is False:
        return NONE
    return None


__all__ = ["CHANNEL_SHARINGS", "CHANNEL_TYPES", "channel_sharing", "channel_type"]

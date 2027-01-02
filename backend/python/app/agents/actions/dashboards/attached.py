"""The dashboard a person opened to change in this chat ("Edit in chat").

Node reads it as that person and hands over its id, its version and what it says; nothing of it comes from the page's text. The
model is given the definition as data and never an id or a version: what it proposes in such a turn names both from here, so
that a save makes the next version of that dashboard and not a new one.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from app.agents.actions.dashboards import words
from app.modules.agents.privacy.ledger import note_personal, note_unnamed
from app.modules.dashboards.contract import (
    Definition,
    DefinitionRefused,
    check_stored,
)
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)

ATTACHED_STATE_KEY: Final = "attached_dashboard"


@dataclass(frozen=True)
class Attached:
    dashboard_id: str
    # The version that was read: a save over a later one is refused.
    version: int
    definition: Definition

    @property
    def tile_ids(self) -> frozenset[str]:
        return frozenset(tile["id"] for tile in self.definition.data["tiles"])

    @property
    def target(self) -> dict[str, Any]:
        """What a proposal says of the dashboard it is for."""
        return {"dashboardId": self.dashboard_id, "baseVersion": self.version}


def is_attached(state: Mapping[str, Any]) -> bool:
    """Whether the turn was sent a dashboard, readable or not."""
    return state.get(ATTACHED_STATE_KEY) is not None


def attached_in(state: Mapping[str, Any]) -> Attached | None:
    """The turn's dashboard; None without one, and for one this version cannot read."""
    sent = state.get(ATTACHED_STATE_KEY)
    if not sent:
        return None
    match sent:
        case {"id": str(dashboard_id), "version": int(version), "definition": raw} if dashboard_id and not isinstance(version, bool):
            try:
                return Attached(dashboard_id, version, check_stored(raw))
            except DefinitionRefused as exc:
                log_event(logger, "dashboards.attached_unreadable", level=logging.WARNING, reason=exc.refusal.code)
        case _:
            log_event(logger, "dashboards.attached_unreadable", level=logging.WARNING, reason="incomplete")
    return None


def attached_text(state: dict[str, Any], *, changeable: bool, max_chars: int) -> str:
    """What follows the person's words in a turn with a dashboard; empty without one. ``changeable``: the run may propose one.
    ``max_chars``: what the request has room for; it is given whole or not at all. A model that was not told what it says can
    propose no change of it: that would put a dashboard in place of one nobody looked at. An answer that was told stays with
    the person who asked, whatever tools it used."""
    if not is_attached(state):
        return ""
    note_unnamed(state)
    note_personal()
    if changeable and (attached := attached_in(state)) is not None:
        text = f"{words.ATTACHED}\n{json.dumps(attached.definition.data, ensure_ascii=False)}"
        if len(text) <= max_chars:
            return text
        log_event(logger, "dashboards.attached_unreadable", level=logging.WARNING, reason="no_room", chars=len(text), max_chars=max_chars)
    state[ATTACHED_STATE_KEY] = {}
    return words.NOT_CHANGEABLE


__all__ = ["ATTACHED_STATE_KEY", "Attached", "attached_in", "attached_text", "is_attached"]

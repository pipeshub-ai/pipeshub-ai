"""What an org's AI mode lets one attempt of a pinned agent run do.

Admission folds the org's stored mode into the run's pin as the ``aiMode.*`` policy dimensions, and the org's live
layer carries its current mode. Each attempt meets the two (``PinnedRunPolicy`` narrows the pin by the live layer),
so a run admitted under cloud is held local when its org turns Private, and one admitted Private never widens: the
locality is ``local_only`` if either side is, and built agents are allowed only if both allow them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pydantic import JsonValue

LOCALITY: Final = "aiMode.locality"
BUILT_AGENTS: Final = "aiMode.builtAgents"


@dataclass(frozen=True)
class RunAiMode:
    local_only: bool
    built_agents: bool


def run_ai_mode(dimensions: Mapping[str, JsonValue]) -> RunAiMode | None:
    """The mode an attempt's effective dimensions hold; ``None`` when neither its pin nor its org's live layer
    carries one (no mode stored and no deployment floor: the run behaves as before modes existed). A row that is
    missing or holds a value this release cannot read is read as the strict answer, never as cloud."""
    locality = dimensions.get(LOCALITY)
    agents = dimensions.get(BUILT_AGENTS)
    if locality is None and agents is None:
        return None
    return RunAiMode(
        local_only=_value(locality) != "any",
        built_agents=_value(agents) is True,
    )


def _value(entry: JsonValue | None) -> JsonValue | None:
    return entry.get("value") if isinstance(entry, dict) else None

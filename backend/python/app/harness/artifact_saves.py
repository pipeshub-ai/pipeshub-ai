"""What saving an artifact shows the model, for the answer's label (ADR-RUN-01 D3).

``save_artifact`` answers with a receipt: the artifact's id, the name the model gave it, its version and visibility,
whether the bytes matched the stored ones (``deduplicated``), and a fixed message. The file's content is the model's
own, already labelled by what the run read and was shown.

Whether that receipt carries content depends on where the save landed. ``register_output`` resolves the name in the
conversation first:

- no artifact has that name: a fresh create. The receipt is version 1, not deduplicated, and holds nothing but what
  the model chose. It carries no content.
- an earlier run's artifact has that name: the save bumps it. Its ``deduplicated`` and its version then say whether
  the new bytes match what that run stored, content this run's label does not hold. It stays unknown.

So the save is declared with a host-claim rule whose fallback is unknown, and the run's review claims no content
only for a receipt that shows a fresh create. Every other receipt, a failed save and a receipt the review cannot read
stay unknown (fail closed). The claim is journaled with the outcome as public readers with no sources, so a run
replayed from its outcomes reads it the same way. Updating or promoting an artifact is not reviewed: its receipt
always names an artifact an earlier run may have written.
"""

from __future__ import annotations

import dataclasses
import json
from typing import TYPE_CHECKING, Final, cast

from harness_core.provenance.rules import HostClaim
from harness_core.provenance.types import NO_CONTENT, ResultProvenance

if TYPE_CHECKING:
    from pydantic import JsonValue

    from harness_core.effects.types import ToolExecution
    from harness_core.provenance.stamp import ResultReview

# ``save_artifact`` under the names a run's port calls it by (the toolset's ``artifacts`` app, either separator).
SAVE_NAMES: Final = frozenset({"artifacts__save_artifact", "artifacts_save_artifact"})
# A save whose receipt shows no fresh create: content nobody can name, as any opaque platform tool's.
ARTIFACT_SAVE_RULE: Final = HostClaim("artifact_save", ResultProvenance("unknown", "first_party", ()))


def is_save(name: str) -> bool:
    """By the model-facing name, or a tool id's (``source@instance/name``)."""
    return (name.rpartition("/")[2] if "@" in name else name) in SAVE_NAMES


def fresh_save(content: JsonValue) -> bool:
    """Whether a save's receipt shows a new artifact: a successful save at version 1 whose bytes were not matched
    against stored ones. A bump of an existing artifact is version 2 or later, or deduplicated."""
    receipt: object = content
    if isinstance(content, str):
        try:
            receipt = json.loads(content)
        except ValueError:
            return False
    if not isinstance(receipt, dict):
        return False
    receipt = cast("dict[str, object]", receipt)
    version = receipt.get("version")
    return (
        receipt.get("success") is True
        and receipt.get("deduplicated") is False
        and isinstance(version, int)
        and not isinstance(version, bool)
        and version == 1
    )


def with_save_review(review: ResultReview | None) -> ResultReview:
    """``review`` (a run's page review, or none), first claiming no content for a save that made a new artifact."""

    async def reviewed(name: str, execution: ToolExecution) -> ToolExecution:
        if is_save(name) and execution.status == "ok" and execution.provenance is None and fresh_save(execution.content):
            execution = dataclasses.replace(execution, provenance=NO_CONTENT)
        return execution if review is None else await review(name, execution)

    return reviewed


__all__ = ["ARTIFACT_SAVE_RULE", "SAVE_NAMES", "fresh_save", "is_save", "with_save_review"]

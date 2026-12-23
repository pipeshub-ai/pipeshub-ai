"""How an earlier turn that ended without a full answer is replayed to a model.

Node sends a turn that failed before an answer as a `bot_response` with `status: "failed"`, one
the person stopped with `status: "stopped"`, and an answer removed because a file it used was
deleted with `status: "source_removed"` and no content. Replayed without a marker, the failed
question reads as still open: the model answers it instead of the current one, and providers that
merge consecutive user turns (Anthropic, Gemini) put both questions in one turn. A removed answer
replayed as an empty answer reads as one that said nothing; the marker says it is gone.
"""

from __future__ import annotations

FAILED = "failed"
STOPPED = "stopped"
SOURCE_REMOVED = "source_removed"

FAILED_ANSWER = "(This turn failed before an answer.)"
STOPPED_ANSWER = "(Stopped by the user.)"
SOURCE_REMOVED_ANSWER = (
    "(This answer was removed because a file it used was deleted. Its content is no longer available: "
    "do not rely on it, quote it or reconstruct it; answer from the sources available now.)"
)
# For payloads that carry no status (a Node that still drops error rows): two questions in a row
# mean the first got no answer, but not why.
UNANSWERED_ANSWER = "(No answer was recorded for this turn.)"

_MARKERS = {FAILED: FAILED_ANSWER, STOPPED: STOPPED_ANSWER, SOURCE_REMOVED: SOURCE_REMOVED_ANSWER}


def replayed_answer(content: str, status: str | None) -> str:
    """The answer text a model sees for an earlier turn: what was said, then how it ended. A removed answer is the
    marker alone: nothing of its text is replayed, even if some reached here."""
    marker = _MARKERS.get(status or "")
    if marker is None:
        return content
    if status == SOURCE_REMOVED:
        return marker
    return f"{content}\n\n{marker}" if content else marker


__all__ = [
    "FAILED",
    "FAILED_ANSWER",
    "SOURCE_REMOVED",
    "SOURCE_REMOVED_ANSWER",
    "STOPPED",
    "STOPPED_ANSWER",
    "UNANSWERED_ANSWER",
    "replayed_answer",
]

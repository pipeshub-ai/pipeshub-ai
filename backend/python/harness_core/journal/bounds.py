"""How large a journal write that carries tool output may be (WP-62).

Node refuses a content object over ``CONTENT_MAX_BYTES`` (``run-content.ts``) with 413 ``CONTENT_TOO_LARGE``, and a
refused write on a run's completion failed the run. An engine child that had fetched two 4.2 MB GitHub tree
listings was cut short; its result for its parent carried every web block it had read (8.7 MB once JSON-encoded),
the put was refused, and the run failed with its 25 workspace revisions unmerged. Tool output is untrusted in size, so
every write that carries it is bounded here, well under the store's limit, before it is made: a tool's result as
journaled, a child's result document, a run's final answer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, cast

from harness_core.contracts import canonical_json

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic import JsonValue

# Node's limit on one content object (``CONTENT_MAX_BYTES`` in run-content.ts); C-5 does not generate it.
CONTENT_MAX_BYTES: Final = 8 * 1024 * 1024
# The body Node's commit route parses (``INTERNAL_JSON_LIMITS['attempt-token']`` in internal-auth.ts, express's
# '10mb'); C-5 does not generate it. A larger commit is refused 413 before Node reads it, and the run fails: four
# parallel searches, each with a 4 MiB citation delta, made one 12 MB ``reads`` commit that way.
COMMIT_MAX_BYTES: Final = 10 * 1024 * 1024
# What one commit's events may take on the wire (``commit_parts.pack`` cuts by it): the rest of the body is its
# envelope and, on the last part, its transition, which holds a child result's reference, never the result.
COMMIT_EVENTS_MAX_BYTES: Final = COMMIT_MAX_BYTES - 256 * 1024
# Array items plus object keys in one request, and in one array or object of it, that Node reads
# (``DEFAULT_MAX_TOTAL_ITEMS`` and ``DEFAULT_MAX_ARRAY_LENGTH`` in array-length-guard.ts); C-5 does not generate them.
# A commit over either is refused 400 whatever its bytes, and the run fails.
COMMIT_MAX_ITEMS: Final = 100_000
CONTAINER_MAX_ITEMS: Final = 10_000
# What one commit's events may hold of them beyond a few each: the rest is those few, the envelope and the transition.
COMMIT_EVENTS_MAX_ITEMS: Final = 90_000
# One tool result as the journal keeps it. The model never reads more than a slice of it (the context compiler caps
# results far lower); an engine reads the full result from the gateway's answer or its shelf file.
TOOL_RESULT_MAX_BYTES: Final = 2 * 1024 * 1024
# What a child hands its parent: its answer, the files it published and the sources its answer cites.
CHILD_RESULT_MAX_BYTES: Final = 2 * 1024 * 1024
# A run's final answer.
ANSWER_MAX_BYTES: Final = 1024 * 1024
# The child result keys a parent cannot do without; anything else is dropped first when the document is too large.
_CORE_CHILD_KEYS: Final = frozenset({"output", "success", "confidence", "needs_input", "truncatedBy", "stopped_early"})


def json_items(value: object) -> tuple[int, int]:
    """``value``'s array items plus object keys, as Node counts a request's, and the most any one container holds."""
    total = longest = 0
    stack: list[object] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            children = cast("dict[str, object]", current).values()
        elif isinstance(current, list | tuple):
            children = cast("Sequence[object]", current)
        else:
            continue
        total += len(children)
        longest = max(longest, len(children))
        stack.extend(child for child in children if isinstance(child, dict | list | tuple))
    return total, longest


def shortened_note(dropped: int) -> str:
    return f"\n\n[… {dropped:,} more characters were not kept: this result was larger than a run's record holds]"


def bounded_text(text: str, max_bytes: int) -> str:
    """``text`` if it fits in ``max_bytes`` of UTF-8 (JSON-escaped, as the journal stores it); else its head and a note
    saying how much was cut."""
    if len(canonical_json(text)) <= max_bytes:
        return text
    # JSON escaping can make a character up to six bytes (a control character): search for the longest head that fits.
    budget = max_bytes - 256
    low, high = 0, len(text)
    while high - low > 64:
        mid = (low + high) // 2
        if len(canonical_json(text[:mid])) <= budget:
            low = mid
        else:
            high = mid
    return text[:low] + shortened_note(len(text) - low)


def bounded_content(content: JsonValue, max_bytes: int = TOOL_RESULT_MAX_BYTES) -> JsonValue:
    """A tool result's content within ``max_bytes``: text is shortened with a note; anything else that is too large is
    kept as its JSON text, shortened."""
    if len(canonical_json(content)) <= max_bytes:
        return content
    if isinstance(content, str):
        return bounded_text(content, max_bytes)
    return bounded_text(canonical_json(content).decode("utf-8"), max_bytes)


def bounded_child_document(
    document: dict[str, JsonValue], max_bytes: int = CHILD_RESULT_MAX_BYTES
) -> tuple[dict[str, JsonValue], bool]:
    """``document`` within ``max_bytes``, and whether anything was dropped: first what is not its answer (the
    sources it cites, the files it lists, kept by its host only as extras), then the answer's tail."""
    if len(canonical_json(document)) <= max_bytes:
        return document, False
    core = {key: value for key, value in document.items() if key in _CORE_CHILD_KEYS}
    files = document.get("files")
    if files is not None and len(canonical_json({**core, "files": files})) <= max_bytes:
        core["files"] = files
    if len(canonical_json(core)) > max_bytes and isinstance(core.get("output"), str):
        rest = len(canonical_json({k: v for k, v in core.items() if k != "output"}))
        core["output"] = bounded_text(str(core["output"]), max(max_bytes - rest - 1024, 1024))
    return core, True


__all__ = [
    "ANSWER_MAX_BYTES",
    "CHILD_RESULT_MAX_BYTES",
    "COMMIT_EVENTS_MAX_BYTES",
    "COMMIT_EVENTS_MAX_ITEMS",
    "COMMIT_MAX_BYTES",
    "COMMIT_MAX_ITEMS",
    "CONTAINER_MAX_ITEMS",
    "CONTENT_MAX_BYTES",
    "TOOL_RESULT_MAX_BYTES",
    "bounded_child_document",
    "bounded_content",
    "bounded_text",
    "json_items",
    "shortened_note",
]

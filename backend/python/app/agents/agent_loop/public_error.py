"""A dict-returning tool's mark for a failure the person may read (ERR-UX).

Kept apart from ``tool_adapter`` so the tools (code-graph) and the code-graph route import it without the adapter's
dependencies. Only the adapter honours it (``_to_tool_output``); harness_core knows only ``ToolOutput.public_reason``.
"""

from __future__ import annotations

from typing import Any

PUBLIC_ERROR_KEY = "_public_error"


def public_error(message: str) -> dict[str, Any]:
    """A failure the person may read as is: words the tool wrote about the caller's input, never an exception's.

    The adapter turns it into ``ToolOutput(error_code="invalid_call", public_reason=message)``; ``_``-keys are cleaned
    off before the model reads the result.
    """
    return {"error": message, PUBLIC_ERROR_KEY: True}


__all__ = ["PUBLIC_ERROR_KEY", "public_error"]

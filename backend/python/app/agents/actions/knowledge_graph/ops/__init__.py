"""The knowledge-graph tools' operations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from harness_core.contracts.generated.enums import ToolErrorCode

# A tool error the model caused and can fix by calling again; the person reads "called incorrectly".
INVALID_CALL: Final[ToolErrorCode] = "invalid_call"


class CallError(str):
    """A refusal of the call's own arguments, for an op that answers ``(False, text)`` to several callers: the tool
    gives it ``INVALID_CALL``, the others read the text."""

    __slots__ = ()

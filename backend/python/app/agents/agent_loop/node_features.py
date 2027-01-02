"""What the Node that sent a classic chat turn shows of its stream and keeps from other readers, by name. A harness run
learns the same from its claim (``NodeClaim.journal_accepts``). An older Node names nothing."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Mapping

# Node sets it itself (`ai.service.command.ts`) and passes on none of a client's.
CHAT_FEATURES_HEADER: Final = "x-pipeshub-chat-features"
_NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")


def chat_features(headers: Mapping[str, str]) -> list[str]:
    names = (name.strip() for name in (headers.get(CHAT_FEATURES_HEADER) or "").split(","))
    return [name for name in names if _NAME.fullmatch(name)]


__all__ = ["CHAT_FEATURES_HEADER", "chat_features"]

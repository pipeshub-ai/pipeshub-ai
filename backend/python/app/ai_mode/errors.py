"""The AI mode could not be decided, and what each kind of caller turns that into.

A mode that cannot be decided sends nothing: no model call is made on a guess. Two kinds:

- ``transient``: the AI settings could not be read and nothing safe was known from before. Chat answers the outage
  message and sends nothing; indexing retries the record with the existing backoff.
- ``unknown_mode``: the stored mode is not one this release knows (a newer release wrote it). Never read as cloud.
  Chat and indexing show a reason an admin can act on, and nothing is retried.
"""

from __future__ import annotations

from typing import Final, Literal

from app.exceptions.indexing_exceptions import AISettingsUnavailableError
from app.utils.llm import LLMNotConfiguredError, LLMUnavailableError

Kind = Literal["transient", "unknown_mode"]

AI_MODE_UNREADABLE: Final = (
    "Your organization's AI settings could not be read just now, so nothing was sent to an AI model. "
    "Try again in a moment."
)
AI_MODE_NOT_UNDERSTOOD: Final = (
    "The AI mode saved for this workspace is not one this version of PipesHub knows, so nothing was sent to an AI "
    "model. An admin can choose a mode again in Workspace → AI Models."
)


class AiModeUnavailable(Exception):
    """The resolver could not decide the org's AI mode. Raised from the store's own error when there is one."""

    def __init__(self, kind: Kind) -> None:
        super().__init__(AI_MODE_UNREADABLE if kind == "transient" else AI_MODE_NOT_UNDERSTOOD)
        self.kind: Kind = kind
        # error_class reads this: an unreadable store is an outage (retried later), an unknown mode is not.
        self.log_error_class = "unavailable" if kind == "transient" else "misconfigured"


class AiModeNotUnderstoodError(LLMNotConfiguredError):
    """The stored AI mode is unknown to this release. A missing-model error for every surface: permanent until an
    admin saves a mode, never retried, and its message is shown as the reason."""

    code = "AI_MODE_UNKNOWN"

    def __init__(self) -> None:
        super().__init__(AI_MODE_NOT_UNDERSTOOD)


def for_chat(exc: AiModeUnavailable) -> Exception:
    """What a chat or agent turn raises in place of ``exc``: the outage (nothing sent, try again) or the admin's
    configuration error. Raise it ``from exc``."""
    if exc.kind == "transient":
        return LLMUnavailableError(AI_MODE_UNREADABLE, sent=False)
    return AiModeNotUnderstoodError()


def for_indexing(exc: AiModeUnavailable) -> Exception:
    """What indexing raises in place of ``exc``: a retried settings outage, or a terminal reason on the record.
    Raise it ``from exc``."""
    if exc.kind == "transient":
        return AISettingsUnavailableError(AI_MODE_UNREADABLE)
    return AiModeNotUnderstoodError()

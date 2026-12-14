"""Locality at the model funnel: in a Private mode, a model that is not local is never built, so nothing is sent.

``app/utils/llm.py`` asks this for every model and embedding client it builds (``require_placement``, next to the
placement port's verdict, never as that port), and the harness asks it for a run's own model. It is the early,
clearly worded refusal; ``app/ai_mode/guard.py`` holds the same rule on every request. A mode that cannot be decided refuses as the caller already words it: an
outage with nothing sent, or a settings error an admin can fix (``app/ai_mode/errors.py``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from app.ai_mode import runtime
from app.ai_mode.provider_targets import entry_is_local
from app.utils.llm import ModelNotAllowedError

AI_MODE_PLACEMENT_REFUSED: Final = "AI_MODE_PLACEMENT_REFUSED"
NO_SECRET_REASON: Final = "a Private AI mode needs the deployment's SECRET_KEY, and this service was started without it"
NOT_LOCAL_REASON: Final = (
    "this workspace runs in a Private AI mode, which only allows models on this network, and the {what} is not one"
)


class ModelNotLocalError(ModelNotAllowedError):
    """A Private AI mode refused a model that is not local, or every model while the deployment has no secret for the
    conversation salt. Nothing was sent. Never retried; its message is the reason shown."""

    code = AI_MODE_PLACEMENT_REFUSED
    # Why, without who is told: an admin's settings check words it for the setting, not for a chat or a file.
    reason: str = ""

    @classmethod
    def because(cls, reason: str, what: str) -> ModelNotLocalError:
        from app.utils.llm import placement_refusal_message

        error = cls(placement_refusal_message(reason, what))
        error.reason = reason
        return error


def _entry(provider: str, config: Mapping[str, Any] | None) -> dict[str, Any]:
    entry = dict(config) if isinstance(config, Mapping) else {}
    if not entry.get("provider"):
        entry["provider"] = provider
    return entry


async def require_local_in_private_mode(
    config_service: Any,  # noqa: ANN401 - the process's ConfigurationService
    model_type: str,
    provider: str,
    config: Mapping[str, Any] | None,
    *,
    what: str = "AI model",
    org_id: str | None = None,
) -> None:
    """Raise ``ModelNotAllowedError`` when the org runs a Private mode and this model is not local. Raises the
    caller's mode error (``errors.for_chat`` or ``errors.for_indexing``) when the mode cannot be decided."""
    from app.ai_mode.errors import AiModeUnavailable, for_chat, for_indexing

    try:
        resolved = await runtime.resolve_for_call(config_service, org_id)
    except AiModeUnavailable as exc:
        raise (for_chat(exc) if runtime.call_is_interactive() else for_indexing(exc)) from exc
    if not resolved.private:
        return
    if not entry_is_local(model_type, _entry(provider, config)):
        raise ModelNotLocalError.because(NOT_LOCAL_REASON.format(what=what), what)
    from app.ai_mode.guard import secret_available

    if not secret_available():
        raise ModelNotLocalError.because(NO_SECRET_REASON, what)

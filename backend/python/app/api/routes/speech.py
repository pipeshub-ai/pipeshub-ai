"""HTTP routes for server-side Text-to-Speech and Speech-to-Text.

These endpoints are used by the chat UI when an admin has configured a
TTS/STT provider under ``/services/aiModels``. When no provider is
configured, the client falls back to the browser's Web Speech API.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.api.middlewares.auth import require_scopes
from app.config.configuration_service import ConfigurationService
from app.config.constants.service import OAuthScopes
from app.containers.query import QueryAppContainer
from app.services.model_identity.boundary import principal_from_request_user
from app.services.model_identity.runtime import call_scope
from app.services.model_identity.workload import Workload
from app.utils.aimodels import (
    SpeechToTextError,
    iter_model_names,
    stt_refusal_reason,
    tts_format_mime,
)
from app.utils.error_class import error_text
from app.utils.llm import (
    get_stt_config,
    get_stt_model_instance,
    get_tts_config,
    get_tts_model_instance,
)
from app.utils.user_errors import provider_response_status
from app.utils.user_messages import action_failed

router = APIRouter()


def _speech_scope(request: Request | None, config_service: ConfigurationService) -> call_scope:
    user = getattr(getattr(request, "state", None), "user", None)
    return call_scope(
        principal_from_request_user(user if isinstance(user, dict) else None),
        Workload.SPEECH,
        config_service=config_service,
        container=getattr(getattr(request, "app", None), "container", None),
    )

# 424: the request was fine, the provider PipesHub depends on refused PipesHub's credentials.
STT_KEY_REJECTED_MESSAGE = (
    "The speech-to-text provider rejected its API key. Ask an admin to check it in Workspace > AI Models."
)
STT_AUDIO_UNREADABLE_MESSAGE = "The speech-to-text provider couldn't read this recording. Try recording again."
_STT_REFUSALS = {
    "key_rejected": (424, STT_KEY_REJECTED_MESSAGE),
    "audio_unreadable": (422, STT_AUDIO_UNREADABLE_MESSAGE),
}


def _transcription_refusal(exc: BaseException) -> HTTPException | None:
    """The 4xx for a transcription the provider refused because of its key or the recording, else ``None``."""
    if isinstance(exc, SpeechToTextError):
        reason = exc.reason
    else:
        reason = stt_refusal_reason(provider_response_status(exc))
    refusal = _STT_REFUSALS.get(reason) if reason else None
    return HTTPException(status_code=refusal[0], detail=refusal[1]) if refusal else None


# Matches OpenAI's audio.transcriptions.create ceiling and keeps self-hosted
# faster-whisper inside a sane single-request budget. Anything above this is
# almost certainly abusive and should be rejected before we buffer it.
MAX_STT_AUDIO_BYTES = 25 * 1024 * 1024

# OpenAI tts-1 / gpt-4o-mini-tts cap input at 4096 characters. We reject at
# the API boundary so a bad client can't run up the bill with huge prompts.
MAX_TTS_TEXT_CHARS = 4096

# Narrow allowlist of response formats we advertise in the UI. Anything else
# falls back to mp3 to keep Content-Type / adapter behaviour predictable.
_ALLOWED_TTS_FORMATS = {"mp3", "opus", "aac", "flac", "wav", "pcm"}

_MAX_TTS_SPEED = 4.0
_MIN_TTS_SPEED = 0.25


async def get_config_service(request: Request) -> ConfigurationService:
    container: QueryAppContainer = request.app.container
    return container.config_service()


async def get_logger(request: Request) -> Any:
    return request.app.container.logger()


class SpeakRequest(BaseModel):
    # Optional here so a missing or null text gets the route's own 400, the same as an empty one, not a 422.
    text: str | None = Field(default=None, description="UTF-8 text to synthesize.")
    voice: str | None = None
    format: str | None = None
    speed: float | None = None


# ---------------------------------------------------------------------------
# Speech-to-Text
# ---------------------------------------------------------------------------


@router.post(
    "/chat/transcribe",
    dependencies=[Depends(require_scopes(OAuthScopes.CONVERSATION_CHAT))],
)
async def transcribe_audio(
    file: UploadFile = File(...),
    language: str | None = Form(None),
    config_service: ConfigurationService = Depends(get_config_service),
    logger: Any = Depends(get_logger),
    request: Request = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    """Transcribe an uploaded audio blob using the configured STT provider.

    Returns ``409`` if no STT provider is configured so the frontend can
    fall back to browser speech recognition.
    """
    instance = await get_stt_model_instance(config_service)
    if instance is None:
        raise HTTPException(
            status_code=409,
            detail="No Speech-to-Text provider configured",
        )
    adapter, config = instance

    audio_bytes = await file.read()
    size = len(audio_bytes)
    if size == 0:
        raise HTTPException(status_code=400, detail="Empty audio payload")
    if size > MAX_STT_AUDIO_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Audio payload too large ({size} bytes). "
                f"Maximum is {MAX_STT_AUDIO_BYTES} bytes."
            ),
        )

    mime = file.content_type or "application/octet-stream"
    logger.info(
        "STT transcribe request: provider=%s model=%s size=%d mime=%s language=%s",
        config.get("provider"),
        adapter.model,
        size,
        mime,
        language,
    )
    try:
        async with _speech_scope(request, config_service):
            text = await adapter.transcribe(
                audio_bytes,
                mime=mime,
                filename=file.filename,
                language=language,
            )
    except HTTPException:
        raise
    except Exception as exc:
        refusal = _transcription_refusal(exc)
        if refusal is not None:
            # The provider's words stay out of the log line too: they can quote the key or the request.
            logger.warning(
                "STT transcribe refused: provider=%s model=%s status=%s answer=%s",
                config.get("provider"),
                adapter.model,
                getattr(exc, "status_code", None) or provider_response_status(exc),
                refusal.status_code,
            )
            raise refusal from exc
        if isinstance(exc, RuntimeError) and not isinstance(exc, SpeechToTextError):
            # Common operator misconfigurations:
            #   - 'whisper': faster-whisper missing (broken env).
            #   - 'wispr':   ffmpeg missing on the host.
            logger.error("STT transcribe runtime error: %s", error_text(exc), exc_info=True)
            raise HTTPException(status_code=500, detail=action_failed("transcribe this recording")) from exc
        # Don't echo SDK error messages to the client — they often contain
        # URLs, request-ids, or other internal context. Log the full
        # details server-side and return a generic upstream failure.
        logger.error(
            "STT transcribe upstream failure: provider=%s model=%s: %s",
            config.get("provider"),
            adapter.model,
            error_text(exc),
            exc_info=True,
        )
        raise HTTPException(
            status_code=502,
            detail="Transcription failed: upstream provider error",
        ) from exc

    return {
        "text": text,
        "provider": config.get("provider"),
        "model": adapter.model,
    }


# ---------------------------------------------------------------------------
# Text-to-Speech
# ---------------------------------------------------------------------------


@router.post(
    "/chat/speak",
    dependencies=[Depends(require_scopes(OAuthScopes.CONVERSATION_CHAT))],
)
async def synthesize_speech(
    payload: SpeakRequest,
    config_service: ConfigurationService = Depends(get_config_service),
    logger: Any = Depends(get_logger),
    request: Request = None,  # type: ignore[assignment]
) -> Response:
    """Synthesize audio for ``payload.text`` using the configured TTS provider.

    Returns ``409`` if no TTS provider is configured.
    """
    if not payload.text or not payload.text.strip():
        raise HTTPException(status_code=400, detail="text is required")
    if len(payload.text) > MAX_TTS_TEXT_CHARS:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Text too long ({len(payload.text)} characters). "
                f"Maximum is {MAX_TTS_TEXT_CHARS} characters."
            ),
        )

    instance = await get_tts_model_instance(config_service)
    if instance is None:
        raise HTTPException(
            status_code=409,
            detail="No Text-to-Speech provider configured",
        )
    adapter, _config = instance

    requested_format = (payload.format or adapter.default_format or "mp3").lower()
    if requested_format not in _ALLOWED_TTS_FORMATS:
        requested_format = "mp3"

    # Clamp speed to OpenAI's accepted range so a bad client can't trigger a
    # 400 from the provider (and to defend against odd float values).
    speed = payload.speed if payload.speed is not None else 1.0
    if speed < _MIN_TTS_SPEED:
        speed = _MIN_TTS_SPEED
    elif speed > _MAX_TTS_SPEED:
        speed = _MAX_TTS_SPEED

    logger.info(
        "TTS synthesize request: provider=%s model=%s chars=%d format=%s",
        adapter.provider,
        adapter.model,
        len(payload.text),
        requested_format,
    )

    try:
        async with _speech_scope(request, config_service):
            audio_bytes = await adapter.synthesize(
                payload.text,
                voice=payload.voice,
                response_format=requested_format,
                speed=speed,
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "TTS synthesize upstream failure: provider=%s model=%s: %s",
            adapter.provider,
            adapter.model,
            error_text(exc),
            exc_info=True,
        )
        raise HTTPException(
            status_code=502,
            detail="Speech synthesis failed: upstream provider error",
        ) from exc

    mime = tts_format_mime(requested_format)

    # We already have the full payload in memory; using Response (instead of
    # StreamingResponse over a one-shot generator) gives us correct
    # Content-Length handling and avoids a needless event-loop hop.
    return Response(
        content=audio_bytes,
        media_type=mime,
        headers={
            "Cache-Control": "no-store",
            "X-TTS-Provider": adapter.provider,
            "X-TTS-Model": adapter.model,
        },
    )


# ---------------------------------------------------------------------------
# Capability discovery (used by the chat UI to choose server vs. browser)
# ---------------------------------------------------------------------------


@router.get(
    "/chat/speech/capabilities",
    dependencies=[Depends(require_scopes(OAuthScopes.CONVERSATION_CHAT))],
)
async def speech_capabilities(
    config_service: ConfigurationService = Depends(get_config_service),
) -> dict[str, Any]:
    """Report whether the server has TTS/STT providers configured.

    The chat UI calls this once on mount to decide between server-side and
    browser Web Speech APIs. Secrets (API keys, etc.) are never returned —
    only the public provider/model summary.
    """
    tts_cfg = await get_tts_config(config_service)
    stt_cfg = await get_stt_config(config_service)

    def _summary(cfg: dict | None) -> dict[str, Any] | None:
        if not cfg:
            return None
        configuration = cfg.get("configuration") or {}
        models = iter_model_names(configuration)
        default_model = models[0] if models else None
        return {
            "provider": cfg.get("provider"),
            # Active model the server will dispatch to — i.e. the default.
            # Kept for backwards compatibility with older chat clients.
            "model": default_model,
            # Explicit default fields the UI can surface without having to
            # re-derive them from the comma-separated list.
            "defaultModel": default_model,
            "models": models,
            # True when this config was picked because it is flagged
            # ``isDefault`` in ``aiModels``, False when we fell back to the
            # first configured entry.
            "isDefault": bool(cfg.get("isDefault")),
            "modelKey": cfg.get("modelKey"),
            "friendlyName": configuration.get("modelFriendlyName"),
        }

    return {
        "tts": _summary(tts_cfg),
        "stt": _summary(stt_cfg),
    }

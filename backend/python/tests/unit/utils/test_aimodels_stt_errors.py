"""The speech-to-text adapters say why a provider refused a transcription, so the route can answer the person who
recorded with a status they can act on: a rejected key (the admin's to fix) apart from a recording the provider
could not read."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.utils.aimodels import (
    SpeechToTextError,
    _GeminiSTTAdapter,
    _OpenRouterSTTAdapter,
    _transcode_to_wispr_wav,
    _WisprFlowSTTAdapter,
    stt_refusal_reason,
)

if TYPE_CHECKING:
    from collections.abc import Callable


def _client_answering(status: int, payload: dict) -> Callable[..., httpx.AsyncClient]:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload, request=request)

    real = httpx.AsyncClient

    def factory(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)

    return factory


def _wav(_audio: bytes) -> bytes:
    return b"RIFF-wav"


@pytest.mark.parametrize(
    ("status", "reason"),
    [(401, "key_rejected"), (403, "key_rejected"), (400, "audio_unreadable"), (413, "audio_unreadable"),
     (415, "audio_unreadable"), (422, "audio_unreadable"), (404, None), (429, None), (503, None), (None, None)],
)
def test_refusal_reason_by_status(status: int | None, reason: str | None) -> None:
    assert stt_refusal_reason(status) == reason


def _adapters() -> list[tuple[str, Callable[[], object]]]:
    return [
        ("openrouter", lambda: _OpenRouterSTTAdapter(model="m", api_key="k")),
        ("gemini", lambda: _GeminiSTTAdapter(model="m", api_key="k")),
        ("wispr", lambda: _WisprFlowSTTAdapter(model="m", api_key="k")),
    ]


@pytest.mark.parametrize(("name", "make"), _adapters())
@pytest.mark.parametrize(("status", "reason"), [(401, "key_rejected"), (415, "audio_unreadable"), (503, None)])
async def test_upstream_status_is_carried(name: str, make: Callable[[], object], status: int, reason: str | None) -> None:
    payload = {"error": {"message": "nope"}}
    with patch("httpx.AsyncClient", side_effect=_client_answering(status, payload)), patch(
        "app.utils.aimodels._transcode_to_wispr_wav", new=AsyncMock(side_effect=_wav)
    ):
        with pytest.raises(SpeechToTextError) as exc_info:
            await make().transcribe(b"audio", mime="audio/webm")

    assert exc_info.value.status_code == status
    assert exc_info.value.reason == reason
    assert f"upstream {status}" in str(exc_info.value)


async def test_gemini_bad_key_answered_400_is_a_rejected_key() -> None:
    payload = {"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.",
                         "status": "INVALID_ARGUMENT"}}
    with patch("httpx.AsyncClient", side_effect=_client_answering(400, payload)):
        with pytest.raises(SpeechToTextError) as exc_info:
            await _GeminiSTTAdapter(model="m", api_key="k").transcribe(b"audio")

    assert exc_info.value.reason == "key_rejected"


async def test_audio_ffmpeg_cannot_decode_is_unreadable() -> None:
    process = SimpleNamespace(communicate=AsyncMock(return_value=(b"", b"Invalid data found")), returncode=1)
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
        with pytest.raises(SpeechToTextError) as exc_info:
            await _transcode_to_wispr_wav(b"not audio")

    assert exc_info.value.reason == "audio_unreadable"


async def test_missing_ffmpeg_stays_a_plain_runtime_error() -> None:
    with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError())):
        with pytest.raises(RuntimeError) as exc_info:
            await _transcode_to_wispr_wav(b"audio")

    assert not isinstance(exc_info.value, SpeechToTextError)

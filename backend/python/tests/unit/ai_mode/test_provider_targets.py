"""A model is local only when its provider sends requests to an address the admin sets, and that address is private.

The provider decides first: a client with a fixed vendor address never reads ``endpoint``, so a local ``endpoint`` on
it says nothing about where its requests go. Node reads the same table (``request-target.ts``).
"""

from __future__ import annotations

import pytest

from app.ai_mode.provider_targets import (
    builder_for,
    entry_is_local,
    target_address,
    target_field,
)

PRIVATE = {"model": "m", "endpoint": "http://10.1.2.3:8000/v1"}


def _entry(provider: object, configuration: object = PRIVATE, locality: object = "local") -> dict[str, object]:
    return {"provider": provider, "configuration": configuration, "locality": locality}


@pytest.mark.parametrize("model_type", ["llm", "slm", "reasoning", "multiModal"])
def test_chat_types_share_the_chat_builder(model_type: str) -> None:
    assert builder_for(model_type) == "chat"


@pytest.mark.parametrize("model_type", ["ocr", "video", "", "nope"])
def test_a_type_with_no_builder_is_never_local(model_type: str) -> None:
    assert builder_for(model_type) is None
    assert entry_is_local(model_type, _entry("openAICompatible")) is False


@pytest.mark.parametrize("provider", ["anthropic", "gemini", "groq", "mistral", "bedrock", "vertexAI", "openRouter"])
def test_a_fixed_vendor_address_is_never_local_whatever_endpoint_says(provider: str) -> None:
    assert target_field("llm", provider) is None
    assert entry_is_local("llm", _entry(provider)) is False


@pytest.mark.parametrize("provider", ["brandNew", "__class__", "", None, 3])
def test_an_unknown_provider_is_never_local(provider: object) -> None:
    assert target_address("llm", provider, PRIVATE) is None
    assert entry_is_local("llm", _entry(provider)) is False


@pytest.mark.parametrize(
    ("model_type", "provider"),
    [("llm", "ollama"), ("llm", "openAICompatible"), ("llm", "lmStudio"), ("llm", "litellmProxy"),
     ("llm", "openAI"), ("embedding", "openAICompatible"), ("embedding", "fireworks"), ("tts", "openAICompatible"),
     ("stt", "openAICompatible"), ("decision", "openAICompatible")],
)
def test_a_self_hosted_address_is_local_only_while_private(model_type: str, provider: str) -> None:
    assert entry_is_local(model_type, _entry(provider)) is True
    public = {"endpoint": "https://api.example.com/v1"}
    assert entry_is_local(model_type, _entry(provider, public)) is False
    assert entry_is_local(model_type, _entry(provider, {})) is False


def test_the_provider_is_read_per_model_type() -> None:
    assert entry_is_local("embedding", _entry("fireworks")) is True
    assert entry_is_local("llm", _entry("fireworks")) is False


@pytest.mark.parametrize("entry", [None, [], _entry("ollama", locality=None), _entry("ollama", locality="remote"),
                                   _entry("ollama", configuration=None), _entry("ollama", {"endpoint": 7})])
def test_anything_not_declared_and_addressed_is_not_local(entry: object) -> None:
    assert entry_is_local("llm", entry) is False


SELF_ROWS = [("embedding", "default"), ("embedding", "huggingFace"), ("embedding", "sentenceTransformers"),
             ("stt", "whisper")]


@pytest.fixture
def no_embedding_server_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBEDDING_SERVER_URL", raising=False)


@pytest.mark.usefixtures("no_embedding_server_setting")
@pytest.mark.parametrize(("model_type", "provider"), SELF_ROWS)
def test_a_model_pipeshub_runs_itself_is_local_with_no_mark_and_no_endpoint(model_type: str, provider: str) -> None:
    assert target_field(model_type, provider) == "self"
    for configuration in ({"model": "m"}, {}, None, {"model": "m", "endpoint": ""}):
        assert entry_is_local(model_type, _entry(provider, configuration, locality=None))
    assert entry_is_local(model_type, _entry(provider, {"model": "m"}, locality="local"))


@pytest.mark.usefixtures("no_embedding_server_setting")
@pytest.mark.parametrize(("model_type", "provider"), SELF_ROWS)
def test_a_model_pipeshub_runs_itself_given_an_endpoint_is_judged_by_it(model_type: str, provider: str) -> None:
    remote = {"model": "m", "endpoint": "https://models.example.com/v1"}
    assert target_address(model_type, provider, remote) == remote["endpoint"]
    assert not entry_is_local(model_type, _entry(provider, remote, locality=None))
    assert not entry_is_local(model_type, _entry(provider, remote))
    assert not entry_is_local(model_type, _entry(provider, PRIVATE, locality=None))
    assert entry_is_local(model_type, _entry(provider, PRIVATE))
    assert not entry_is_local(model_type, _entry(provider, {"endpoint": "   "}, locality=None))


def test_the_embedders_stop_being_local_when_the_embedding_server_is_public(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBEDDING_SERVER_URL", "https://embeddings.example.com")
    for provider in ("default", "huggingFace", "sentenceTransformers"):
        assert not entry_is_local("embedding", _entry(provider, {"model": "m"}, locality=None)), provider
    assert entry_is_local("stt", _entry("whisper", {"model": "m"}, locality=None)), "whisper runs in process"
    monkeypatch.setenv("EMBEDDING_SERVER_URL", "http://embedding-server:8002")
    assert entry_is_local("embedding", _entry("default", {"model": "m"}, locality=None))


def test_self_is_a_row_of_its_builder_only() -> None:
    assert target_field("llm", "whisper") is None
    assert target_field("llm", "default") is None
    assert target_field("stt", "default") is None
    assert not entry_is_local("llm", _entry("default", {"model": "m"}, locality=None))


@pytest.mark.parametrize("model_type", ["tts", "stt"])
def test_gemini_speech_clients_send_requests_to_their_endpoint(model_type: str) -> None:
    # The Gemini TTS and STT adapters take ``endpoint`` (default: Google's address), unlike Gemini chat and embedding.
    assert target_field(model_type, "gemini") == "endpoint"
    assert entry_is_local(model_type, _entry("gemini"))
    assert target_field("llm", "gemini") is None
    assert target_field("embedding", "gemini") is None

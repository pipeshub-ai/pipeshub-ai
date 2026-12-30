
import pytest

from app.modules.transformers.embed_admission import is_local_entry
from app.utils.aimodels import is_local_cpu_embedding_provider, served_on_gpu


def test_none_provider_is_local() -> None:
    """Verify that an unconfigured provider is treated as local."""
    assert is_local_cpu_embedding_provider(
        None, "https://api.openai.com/v1"
    ) is True


@pytest.mark.parametrize(
    "provider",
    ["default", "huggingFace", "sentenceTransformers"],
)
def test_local_cpu_providers_are_local(provider: str) -> None:
    """Verify that providers designated as local are classified correctly."""
    assert (
        is_local_cpu_embedding_provider(provider, "https://api.openai.com/v1")
        is True
    )


@pytest.mark.parametrize(
    "provider",
    ["openAI", "voyage"],
)
def test_cloud_providers_remain_remote_on_local_endpoint(provider: str) -> None:
    """Verify that cloud providers remain remote even on a local endpoint."""
    assert (
        is_local_cpu_embedding_provider(provider, "http://127.0.0.1:8000")
        is False
    )


def test_provider_name_is_case_sensitive() -> None:
    """Verify that provider names are matched case-sensitively."""
    assert (
        is_local_cpu_embedding_provider("Ollama", "http://localhost:11434")
        is False
    )


@pytest.mark.parametrize(
    "endpoint",
    ["", None],
)
def test_ollama_without_endpoint_is_remote(endpoint: str | None) -> None:
    """Verify that Ollama without an endpoint is treated as remote."""
    assert is_local_cpu_embedding_provider("ollama", endpoint) is False


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://localhost:11434",
        "http://localhost.",
        "http://127.0.0.1:11434",
        "http://[::1]:8080",
        "http://10.1.2.3:11434",
        "http://embeddings.local/v1",
        "http://embed.svc:9",
        "http://embeddings.localhost/v1",
        "ollama:11434",
    ],
)
def test_ollama_with_local_endpoint_is_local(endpoint: str) -> None:
    """Verify that Ollama endpoints on local addresses are classified as local."""
    assert is_local_cpu_embedding_provider("ollama", endpoint) is True


@pytest.mark.parametrize(
    "endpoint",
    ["https://api.openai.com/v1", "http://8.8.8.8:11434"],
)
def test_ollama_with_remote_endpoint_is_remote(endpoint: str) -> None:
    """Verify that Ollama endpoints on remote addresses are classified as remote."""
    assert is_local_cpu_embedding_provider("ollama", endpoint) is False


@pytest.mark.parametrize(
    "provider",
    ["lmStudio", "litellmProxy", "openAICompatible"],
)
def test_self_hostable_providers_with_local_endpoint(provider: str) -> None:
    """Verify that self-hostable providers with local endpoints are local."""
    assert (
        is_local_cpu_embedding_provider(provider, "http://127.0.0.1:8000")
        is True
    )


@pytest.mark.parametrize(
    "provider",
    ["lmStudio", "litellmProxy", "openAICompatible"],
)
def test_self_hostable_providers_with_remote_endpoint(provider: str) -> None:
    """Verify that self-hostable providers with remote endpoints remain remote."""
    assert (
        is_local_cpu_embedding_provider(provider, "https://api.openai.com/v1")
        is False
    )


@pytest.mark.parametrize("provider", ["ollama", "openAICompatible", "lmStudio", "litellmProxy"])
def test_a_private_server_marked_as_a_gpu_one_is_remote(provider: str) -> None:
    """The admin's switch wins over the address, for every provider that offers it."""
    endpoint = "http://10.0.0.7:8000/v1"
    assert is_local_cpu_embedding_provider(provider, endpoint) is True
    assert is_local_cpu_embedding_provider(provider, endpoint, on_gpu=True) is False


def test_the_gpu_switch_does_not_make_the_built_in_model_remote() -> None:
    """The bundled model always runs beside the app."""
    assert is_local_cpu_embedding_provider("default", None, on_gpu=True) is True


@pytest.mark.parametrize(
    ("configuration", "expected"),
    [({"servedOnGpu": True}, True), ({"servedOnGpu": False}, False), ({"servedOnGpu": "true"}, False), ({}, False), (None, False)],
)
def test_only_a_saved_true_marks_a_gpu_server(configuration: dict | None, expected: bool) -> None:
    """Anything else keeps the rule by address."""
    assert served_on_gpu(configuration) is expected


def test_a_saved_model_with_the_switch_is_indexed_as_a_remote_one() -> None:
    """The model entry as it is stored, through the check that sizes indexing."""
    entry = {"provider": "openAICompatible", "configuration": {"endpoint": "http://gpu-box:8000/v1"}}
    assert is_local_entry(entry) is True
    entry["configuration"]["servedOnGpu"] = True
    assert is_local_entry(entry) is False

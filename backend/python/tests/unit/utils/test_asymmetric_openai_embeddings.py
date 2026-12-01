"""Unit tests for asymmetric OpenAI-compatible embeddings (input_type support)."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_openai.embeddings import OpenAIEmbeddings

from app.config.ai_models.providers.openai_compatible import OpenAICompatibleProvider
from app.config.ai_models.types import ModelCapability
from app.utils.aimodels import get_embedding_model
from app.utils.custom_embeddings import AsymmetricOpenAIEmbeddings


def _make_embeddings(**kwargs) -> AsymmetricOpenAIEmbeddings:
    emb = AsymmetricOpenAIEmbeddings(
        model="nvidia/nemotron-3.5-embed-8b",
        api_key="test-key",
        base_url="https://integrate.api.nvidia.com/v1",
        check_embedding_ctx_length=False,
        **kwargs,
    )
    return emb


class TestAsymmetricOpenAIEmbeddings:
    def test_embed_documents_sends_passage_input_type(self) -> None:
        emb = _make_embeddings()
        mock_client = MagicMock()
        mock_client.create.return_value = {"data": [{"embedding": [0.1, 0.2]}]}
        object.__setattr__(emb, "client", mock_client)

        result = emb.embed_documents(["hello world"])

        assert result == [[0.1, 0.2]]
        assert mock_client.create.call_args.kwargs["extra_body"] == {
            "input_type": "passage"
        }

    def test_embed_query_sends_query_input_type(self) -> None:
        emb = _make_embeddings()
        mock_client = MagicMock()
        mock_client.create.return_value = {"data": [{"embedding": [0.3, 0.4]}]}
        object.__setattr__(emb, "client", mock_client)

        result = emb.embed_query("search query")

        assert result == [0.3, 0.4]
        assert mock_client.create.call_args.kwargs["extra_body"] == {
            "input_type": "query"
        }

    @pytest.mark.asyncio
    async def test_aembed_documents_sends_passage_input_type(self) -> None:
        emb = _make_embeddings()
        mock_async_client = MagicMock()
        mock_async_client.create = AsyncMock(
            return_value={"data": [{"embedding": [0.5, 0.6]}]}
        )
        object.__setattr__(emb, "async_client", mock_async_client)

        result = await emb.aembed_documents(["doc text"])

        assert result == [[0.5, 0.6]]
        assert mock_async_client.create.call_args.kwargs["extra_body"] == {
            "input_type": "passage"
        }

    @pytest.mark.asyncio
    async def test_aembed_query_sends_query_input_type(self) -> None:
        emb = _make_embeddings()
        mock_async_client = MagicMock()
        mock_async_client.create = AsyncMock(
            return_value={"data": [{"embedding": [0.7, 0.8]}]}
        )
        object.__setattr__(emb, "async_client", mock_async_client)

        result = await emb.aembed_query("async query")

        assert result == [0.7, 0.8]
        assert mock_async_client.create.call_args.kwargs["extra_body"] == {
            "input_type": "query"
        }

    def test_preserves_caller_extra_body_and_explicit_input_type(self) -> None:
        emb = _make_embeddings()
        mock_client = MagicMock()
        mock_client.create.return_value = {"data": [{"embedding": [1.0]}]}
        object.__setattr__(emb, "client", mock_client)

        emb.embed_documents(
            ["text"],
            extra_body={"truncate": "END", "input_type": "custom"},
        )

        assert mock_client.create.call_args.kwargs["extra_body"] == {
            "truncate": "END",
            "input_type": "custom",
        }


class TestOpenAICompatibleAsymmetricFactoryAndSchema:
    @pytest.mark.parametrize("flag", [True, "true"])
    def test_factory_returns_asymmetric_embeddings_when_enabled(self, flag) -> None:
        emb = get_embedding_model(
            "openAICompatible",
            {
                "configuration": {
                    "model": "nvidia/nemotron-3.5-embed-8b",
                    "apiKey": "test-key",
                    "endpoint": "https://integrate.api.nvidia.com/v1",
                    "asymmetricInputType": flag,
                }
            },
        )
        assert isinstance(emb, AsymmetricOpenAIEmbeddings)
        assert isinstance(emb, OpenAIEmbeddings)

    @pytest.mark.parametrize("flag", [False, "false", None])
    def test_factory_returns_plain_openai_embeddings_when_disabled(self, flag) -> None:
        config = {
            "model": "text-embedding-3-small",
            "apiKey": "test-key",
            "endpoint": "https://api.example.com/v1",
        }
        if flag is not None:
            config["asymmetricInputType"] = flag
        emb = get_embedding_model("openAICompatible", {"configuration": config})
        assert type(emb) is OpenAIEmbeddings

    def test_provider_schema_exposes_asymmetric_input_type_field(self) -> None:
        fields = OpenAICompatibleProvider._provider_metadata["fields"][
            ModelCapability.EMBEDDING.value
        ]
        by_name = {f["name"]: f for f in fields}
        assert "asymmetricInputType" in by_name
        assert by_name["asymmetricInputType"]["fieldType"] == "BOOLEAN"
        assert by_name["asymmetricInputType"]["defaultValue"] is False

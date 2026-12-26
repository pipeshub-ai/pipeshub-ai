"""Unit tests for Vertex AI branches in app.utils.aimodels."""

import json
from unittest.mock import MagicMock, patch

import pytest

from app.utils.aimodels import (
    MAX_OUTPUT_TOKENS,
    EmbeddingProvider,
    LLMProvider,
    ModelSettingsError,
    _create_vertex_credentials,
    get_embedding_model,
    get_generator_model,
)


def _minimal_service_account_dict() -> dict:
    return {
        "type": "service_account",
        "project_id": "test-project-123",
        "private_key_id": "keyid",
        "private_key": (
            "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\n"
            "-----END PRIVATE KEY-----\n"
        ),
        "client_email": "vertex@test-project-123.iam.gserviceaccount.com",
        "client_id": "123456789",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
    }


class TestCreateVertexCredentials:
    def test_valid_json_returns_credentials(self):
        sa = _minimal_service_account_dict()
        payload = json.dumps(sa)
        mock_creds = MagicMock()
        with patch(
            "google.oauth2.service_account.Credentials.from_service_account_info",
            return_value=mock_creds,
        ) as mock_from_info:
            out = _create_vertex_credentials(payload)
        mock_from_info.assert_called_once()
        call_info = mock_from_info.call_args[0][0]
        assert call_info["project_id"] == "test-project-123"
        assert out is mock_creds

    def test_invalid_json_raises(self):
        with pytest.raises(ModelSettingsError, match="isn't a valid service account key") as exc_info:
            _create_vertex_credentials("not json {")
        assert isinstance(exc_info.value.__cause__, json.JSONDecodeError)

    @pytest.mark.parametrize("key_file", ["null", "[]", "42", '"text"'])
    def test_json_that_is_not_an_object_raises_settings_error(self, key_file: str) -> None:
        with pytest.raises(ModelSettingsError, match="isn't a valid service account key"):
            _create_vertex_credentials(key_file)

    def test_incomplete_service_account_raises(self):
        bad = json.dumps({"type": "service_account", "project_id": "x"})
        with pytest.raises(ModelSettingsError, match="isn't a valid service account key") as exc_info:
            _create_vertex_credentials(bad)
        assert "client_email" not in str(exc_info.value)


class TestGetEmbeddingModelVertexAI:
    def _config(self, **overrides):
        base = {
            "configuration": {
                "model": "text-embedding-004",
                "project": "my-gcp-project",
                "location": "europe-west4",
                "serviceAccountJson": json.dumps(_minimal_service_account_dict()),
            },
            "isDefault": True,
        }
        base["configuration"].update(overrides)
        return base

    @patch("google.oauth2.service_account.Credentials.from_service_account_info")
    @patch("langchain_google_genai.GoogleGenerativeAIEmbeddings")
    def test_builds_vertex_embeddings(self, mock_emb_cls, _mock_from_info):
        mock_emb_cls.return_value = MagicMock()
        cfg = self._config()
        result = get_embedding_model(EmbeddingProvider.VERTEX_AI.value, cfg)
        mock_emb_cls.assert_called_once()
        kwargs = mock_emb_cls.call_args.kwargs
        assert kwargs["model"] == "text-embedding-004"
        assert kwargs["project"] == "my-gcp-project"
        assert kwargs["location"] == "europe-west4"
        assert kwargs["credentials"] is not None
        assert "output_dimensionality" not in kwargs
        from app.services.llm_gateway.embed_rate import unwrap_embeddings

        assert unwrap_embeddings(result) is mock_emb_cls.return_value  # remote clients sit under the rate-limit wrapper

    @patch("google.oauth2.service_account.Credentials.from_service_account_info")
    @patch("langchain_google_genai.GoogleGenerativeAIEmbeddings")
    def test_default_location_when_empty(self, mock_emb_cls, _mock_from_info):
        mock_emb_cls.return_value = MagicMock()
        cfg = self._config(location="")
        get_embedding_model(EmbeddingProvider.VERTEX_AI.value, cfg)
        assert mock_emb_cls.call_args.kwargs["location"] == "us-central1"

    @patch("google.oauth2.service_account.Credentials.from_service_account_info")
    @patch("langchain_google_genai.GoogleGenerativeAIEmbeddings")
    def test_dimensions_forwarded(self, mock_emb_cls, _mock_from_info):
        mock_emb_cls.return_value = MagicMock()
        cfg = self._config(dimensions=768)
        get_embedding_model(EmbeddingProvider.VERTEX_AI.value, cfg)
        assert mock_emb_cls.call_args.kwargs["output_dimensionality"] == 768

    def test_missing_service_account_raises(self):
        cfg = self._config()
        del cfg["configuration"]["serviceAccountJson"]
        with pytest.raises(ValueError, match="service account JSON"):
            get_embedding_model(EmbeddingProvider.VERTEX_AI.value, cfg)

    def test_missing_project_raises(self):
        cfg = self._config()
        del cfg["configuration"]["project"]
        with pytest.raises(ValueError, match="GCP Project ID"):
            get_embedding_model(EmbeddingProvider.VERTEX_AI.value, cfg)


class TestGetGeneratorModelVertexAI:
    def _config(self, **overrides):
        base = {
            "configuration": {
                "model": "gemini-2.5-flash",
                "project": "my-gcp-project",
                "location": "us-east1",
                "serviceAccountJson": json.dumps(_minimal_service_account_dict()),
                "temperature": 0.7,
            },
            "isDefault": True,
        }
        for k, v in overrides.items():
            if k in ("isReasoning",):
                base[k] = v
            else:
                base["configuration"][k] = v
        return base

    @patch("google.oauth2.service_account.Credentials.from_service_account_info")
    @patch("langchain_google_genai.ChatGoogleGenerativeAI")
    def test_builds_chat_vertex(self, mock_chat_cls, _mock_from_info):
        mock_chat_cls.return_value = MagicMock()
        cfg = self._config()
        result = get_generator_model(LLMProvider.VERTEX_AI.value, cfg)
        mock_chat_cls.assert_called_once()
        kwargs = mock_chat_cls.call_args.kwargs
        assert kwargs["model"] == "gemini-2.5-flash"
        assert kwargs["project"] == "my-gcp-project"
        assert kwargs["location"] == "us-east1"
        assert kwargs["temperature"] == 0.7
        assert kwargs["max_tokens"] == MAX_OUTPUT_TOKENS
        assert kwargs["max_retries"] == 2
        assert result is mock_chat_cls.return_value

    @patch("google.oauth2.service_account.Credentials.from_service_account_info")
    @patch("langchain_google_genai.ChatGoogleGenerativeAI")
    def test_model_name_does_not_affect_temperature(self, mock_chat_cls, _mock_from_info):
        """Gemini model id alone does not force reasoning temperature (use isReasoning or gpt-5 id)."""
        mock_chat_cls.return_value = MagicMock()
        cfg = self._config(model="gemini-2.5-flash", temperature=0.5)
        get_generator_model(LLMProvider.VERTEX_AI.value, cfg)
        assert mock_chat_cls.call_args.kwargs["temperature"] == 0.5

    @patch("google.oauth2.service_account.Credentials.from_service_account_info")
    @patch("langchain_google_genai.ChatGoogleGenerativeAI")
    def test_gpt5_model_id_forces_reasoning_temperature(self, mock_chat_cls, _mock_from_info):
        mock_chat_cls.return_value = MagicMock()
        cfg = self._config(model="gpt-5-mini", temperature=0.2)
        get_generator_model(LLMProvider.VERTEX_AI.value, cfg)
        assert mock_chat_cls.call_args.kwargs["temperature"] == 1

    @patch("google.oauth2.service_account.Credentials.from_service_account_info")
    @patch("langchain_google_genai.ChatGoogleGenerativeAI")
    def test_gpt5_chat_model_id_does_not_force_reasoning_temperature(self, mock_chat_cls, _mock_from_info):
        """`gpt-5-chat` (and dated variants) are non-reasoning chat models —
        they must NOT be forced to temperature=1 just because their name
        contains "gpt-5" (see `_is_openai_gpt5_model`'s chat exclusion)."""
        mock_chat_cls.return_value = MagicMock()
        cfg = self._config(model="gpt-5-chat", temperature=0.2)
        get_generator_model(LLMProvider.VERTEX_AI.value, cfg)
        assert mock_chat_cls.call_args.kwargs["temperature"] == 0.2

    @patch("google.oauth2.service_account.Credentials.from_service_account_info")
    @patch("langchain_google_genai.ChatGoogleGenerativeAI")
    def test_reasoning_flag_alone_does_not_force_temperature_for_non_openai_model(
        self, mock_chat_cls, _mock_from_info,
    ):
        """`isReasoning=True` on its own must NOT force temperature=1 for a
        Vertex AI model — Vertex hosts Google's own Gemini reasoning models,
        which have no such restriction (unlike OpenAI's actual API). Only an
        `_is_openai_gpt5_model`-matching name (see the test above) or a
        direct OpenAI/Azure OpenAI provider should trigger it — see
        `_default_temperature` in `app/utils/aimodels.py`."""
        mock_chat_cls.return_value = MagicMock()
        cfg = self._config(model="some-model", temperature=0.2)
        cfg["isReasoning"] = True
        get_generator_model(LLMProvider.VERTEX_AI.value, cfg)
        assert mock_chat_cls.call_args.kwargs["temperature"] == 0.2

    def test_missing_service_account_raises(self):
        cfg = self._config()
        del cfg["configuration"]["serviceAccountJson"]
        with pytest.raises(ValueError, match="service account JSON"):
            get_generator_model(LLMProvider.VERTEX_AI.value, cfg)

    def test_missing_project_raises(self):
        cfg = self._config()
        del cfg["configuration"]["project"]
        with pytest.raises(ValueError, match="GCP Project ID"):
            get_generator_model(LLMProvider.VERTEX_AI.value, cfg)

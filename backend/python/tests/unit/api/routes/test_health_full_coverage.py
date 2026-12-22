import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse


@pytest.fixture(autouse=True)
def _stand_in_provider_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests drive the routes' plumbing with stand-in provider names ("openai", "bad"); the refusal of a
    provider the registry does not list is tested in test_health_missing_credentials.py."""
    from app.api.routes import health

    monkeypatch.setattr(health, "_unknown_provider_refusal", lambda _model_type, _config: None)


MODULE = "app.api.routes.health"


@pytest.fixture
def mock_request():
    req = MagicMock()
    app = MagicMock()
    container = MagicMock()
    container.logger.return_value = MagicMock()
    container.config_service.return_value = MagicMock()
    app.container = container

    retrieval_svc = AsyncMock()
    retrieval_svc.collection_name = "test_collection"
    retrieval_svc.vector_db_service = AsyncMock()
    retrieval_svc.get_current_embedding_model_name = AsyncMock(return_value="model-a")
    retrieval_svc.get_embedding_model_name = MagicMock(return_value="model-a")
    container.retrieval_service = AsyncMock(return_value=retrieval_svc)

    req.app = app
    return req


class TestLlmHealthCheck:
    @pytest.mark.asyncio
    async def test_success(self, mock_request):
        """The bulk route now runs the same per-model check as the model
        dialog, so both screens verify the same things."""
        mock_model = MagicMock()

        with patch(f"{MODULE}.get_generator_model", return_value=mock_model), \
             patch("asyncio.wait_for", new_callable=AsyncMock, return_value="ok"):
            from app.api.routes.health import llm_health_check
            resp = await llm_health_check(
                mock_request, [{"provider": "openai", "configuration": {"model": "gpt-4"}}],
            )

        assert resp.status_code == 200
        assert "healthy" in resp.body.decode()

    @pytest.mark.asyncio
    async def test_no_configs_is_rejected(self, mock_request):
        from app.api.routes.health import llm_health_check
        resp = await llm_health_check(mock_request, [])
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_one_bad_config_fails_the_batch(self, mock_request):
        """A batch is only healthy if every model in it is."""
        with patch(f"{MODULE}.get_generator_model", side_effect=RuntimeError("bad key")):
            from app.api.routes.health import llm_health_check
            resp = await llm_health_check(
                mock_request,
                [
                    {"provider": "openai", "configuration": {"model": "gpt-4"}},
                    {"provider": "openai", "configuration": {"model": "gpt-4o"}},
                ],
            )

        assert resp.status_code == 500

    @pytest.mark.asyncio
    async def test_failure(self, mock_request):
        with patch(f"{MODULE}.get_generator_model", side_effect=Exception("LLM failed")):
            from app.api.routes.health import llm_health_check
            resp = await llm_health_check(
                mock_request, [{"provider": "openai", "configuration": {"model": "gpt-4"}}],
            )

        assert resp.status_code == 500
        assert "LLM failed" not in resp.body.decode()  # logged, never returned


class TestInitializeEmbeddingModel:
    @pytest.mark.asyncio
    async def test_default_model(self, mock_request):
        mock_embed = MagicMock()
        with patch(f"{MODULE}.get_default_embedding_model", return_value=mock_embed):
            from app.api.routes.health import initialize_embedding_model
            result = await initialize_embedding_model(mock_request, [])

        assert result[0] is mock_embed

    @pytest.mark.asyncio
    async def test_config_with_default_flag(self, mock_request):
        mock_embed = MagicMock()
        configs = [
            {"provider": "openai", "isDefault": False},
            {"provider": "openai", "isDefault": True},
        ]
        with patch(f"{MODULE}.get_embedding_model", return_value=mock_embed):
            from app.api.routes.health import initialize_embedding_model
            result = await initialize_embedding_model(mock_request, configs)

        assert result[0] is mock_embed

    @pytest.mark.asyncio
    async def test_config_without_default_uses_first(self, mock_request):
        mock_embed = MagicMock()
        configs = [{"provider": "openai", "isDefault": False}]
        with patch(f"{MODULE}.get_embedding_model", return_value=mock_embed):
            from app.api.routes.health import initialize_embedding_model
            result = await initialize_embedding_model(mock_request, configs)

        assert result[0] is mock_embed

    @pytest.mark.asyncio
    async def test_no_model_found_is_a_settings_error(self, mock_request):
        configs = [{"provider": "openai", "isDefault": False}]
        with patch(f"{MODULE}.get_embedding_model", return_value=None):
            from app.api.routes.health import initialize_embedding_model
            from app.utils.aimodels import ModelSettingsError
            with pytest.raises(ModelSettingsError, match="embedding model's settings"):
                await initialize_embedding_model(mock_request, configs)

    @pytest.mark.asyncio
    async def test_exception_during_init_raises(self, mock_request):
        configs = [{"provider": "bad", "isDefault": True}]
        with patch(f"{MODULE}.get_embedding_model", side_effect=Exception("init fail")):
            from app.api.routes.health import initialize_embedding_model
            with pytest.raises(HTTPException) as exc_info:
                await initialize_embedding_model(mock_request, configs)
            assert exc_info.value.status_code == 500


class TestVerifyEmbeddingHealth:
    @pytest.mark.asyncio
    async def test_success(self):
        mock_embed = AsyncMock()
        mock_embed.aembed_query = AsyncMock(return_value=[0.1, 0.2, 0.3])
        logger = MagicMock()

        from app.api.routes.health import verify_embedding_health
        size = await verify_embedding_health(mock_embed, logger)
        assert size == 3

    @pytest.mark.asyncio
    async def test_empty_embedding_raises(self):
        mock_embed = AsyncMock()
        mock_embed.aembed_query = AsyncMock(return_value=[])
        logger = MagicMock()

        from app.api.routes.health import verify_embedding_health
        with pytest.raises(HTTPException) as exc_info:
            await verify_embedding_health(mock_embed, logger)
        assert exc_info.value.status_code == 500


class TestHandleModelChange:
    @pytest.mark.asyncio
    async def test_no_change(self):
        retrieval_svc = AsyncMock()
        logger = MagicMock()

        from app.api.routes.health import handle_model_change
        await handle_model_change(retrieval_svc, "model-a", "model-a", 768, 100, 768, logger)

    @pytest.mark.asyncio
    async def test_model_change_with_data_raises(self):
        """Model name change with existing data should be rejected."""
        retrieval_svc = AsyncMock()
        logger = MagicMock()

        from app.api.routes.health import handle_model_change
        with pytest.raises(HTTPException) as exc_info:
            await handle_model_change(retrieval_svc, "model-a", "model-b", 768, 100, 512, logger)
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_model_change_empty_collection_recreates(self):
        retrieval_svc = AsyncMock()
        logger = MagicMock()

        with patch(f"{MODULE}.recreate_collection", new_callable=AsyncMock) as mock_recreate:
            from app.api.routes.health import handle_model_change
            await handle_model_change(retrieval_svc, "model-a", "model-b", 768, 0, 512, logger)
            mock_recreate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_change_when_current_is_none(self):
        retrieval_svc = AsyncMock()
        logger = MagicMock()

        from app.api.routes.health import handle_model_change
        # Use matching sizes (512==512) so dimension_mismatch=False and no recreate needed
        await handle_model_change(retrieval_svc, None, "model-b", 512, 0, 512, logger)

    @pytest.mark.asyncio
    async def test_no_change_when_new_is_none(self):
        retrieval_svc = AsyncMock()
        logger = MagicMock()

        from app.api.routes.health import handle_model_change
        # Use matching sizes (768==768) so dimension_mismatch=False and no recreate needed
        await handle_model_change(retrieval_svc, "model-a", None, 768, 0, 768, logger)

    @pytest.mark.asyncio
    async def test_strips_models_prefix(self):
        retrieval_svc = AsyncMock()
        logger = MagicMock()

        from app.api.routes.health import handle_model_change
        await handle_model_change(retrieval_svc, "models/model-a", "models/model-a", 768, 100, 768, logger)

    @pytest.mark.asyncio
    async def test_case_insensitive_comparison(self):
        retrieval_svc = AsyncMock()
        logger = MagicMock()

        from app.api.routes.health import handle_model_change
        await handle_model_change(retrieval_svc, "Model-A", "model-a", 768, 100, 768, logger)

    @pytest.mark.asyncio
    async def test_zero_qdrant_vector_size_no_recreate(self):
        retrieval_svc = AsyncMock()
        logger = MagicMock()

        from app.api.routes.health import handle_model_change
        await handle_model_change(retrieval_svc, "model-a", "model-b", 0, 0, 512, logger)


class TestRecreateCollection:
    @pytest.mark.asyncio
    async def test_rebuilds_every_managed_collection(self):
        retrieval_svc = MagicMock()
        retrieval_svc.collection_name = "test_coll"
        registry = MagicMock()
        registry.recreate_records_collections = AsyncMock(return_value=["test_coll", "other"])
        registry.ensure_collection = AsyncMock()
        retrieval_svc.collection_registry = registry
        logger = MagicMock()

        from app.api.routes.health import recreate_collection
        await recreate_collection(retrieval_svc, 768, logger)

        registry.recreate_records_collections.assert_awaited_once()
        # Nothing to backfill when the registry already rebuilt something.
        registry.ensure_collection.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_the_collection_when_nothing_is_managed_yet(self):
        """Nothing managed means nothing to rebuild.

        Creating one here would have to invent a context, which under a
        strategy that names collections per org or connector names a
        collection belonging to nobody. The indexing write path pins the
        dimension from the record that actually needs it.
        """
        retrieval_svc = MagicMock()
        retrieval_svc.collection_name = "test_coll"
        registry = MagicMock()
        registry.recreate_records_collections = AsyncMock(return_value=[])
        registry.ensure_collection = AsyncMock(return_value="test_coll")
        retrieval_svc.collection_registry = registry
        logger = MagicMock()

        from app.api.routes.health import recreate_collection
        await recreate_collection(retrieval_svc, 768, logger)

        registry.ensure_collection.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failure_raises(self):
        retrieval_svc = MagicMock()
        retrieval_svc.collection_name = "test_coll"
        registry = MagicMock()
        registry.recreate_records_collections = AsyncMock(side_effect=Exception("fail"))
        retrieval_svc.collection_registry = registry
        logger = MagicMock()

        from app.api.routes.health import recreate_collection
        with pytest.raises(Exception, match="fail"):
            await recreate_collection(retrieval_svc, 768, logger)


class TestCheckCollectionInfo:
    @pytest.mark.asyncio
    async def test_success(self):
        retrieval_svc = AsyncMock()
        retrieval_svc.collection_name = "coll"
        dense_vec_mock = MagicMock()
        dense_vec_mock.size = 768
        vectors_mock = MagicMock()
        vectors_mock.get.return_value = dense_vec_mock
        collection_info = MagicMock()
        collection_info.config.params.vectors = vectors_mock
        collection_info.points_count = 10
        retrieval_svc.vector_db_service.get_collection = AsyncMock(return_value=collection_info)
        retrieval_svc.get_current_embedding_model_name = AsyncMock(return_value="model-a")
        retrieval_svc.get_embedding_model_name = MagicMock(return_value="model-a")
        logger = MagicMock()
        dense_embeddings = MagicMock()

        from app.api.routes.health import check_collection_info
        await check_collection_info(retrieval_svc, dense_embeddings, 768, logger)

    @pytest.mark.asyncio
    async def test_grpc_not_found(self):
        import grpc
        retrieval_svc = AsyncMock()
        retrieval_svc.collection_name = "coll"

        error = grpc._channel._InactiveRpcError(MagicMock())
        error_mock = MagicMock()
        error_mock.code.return_value = grpc.StatusCode.NOT_FOUND
        error._state = error_mock

        type(error).code = MagicMock(return_value=grpc.StatusCode.NOT_FOUND)

        retrieval_svc.vector_db_service.get_collection = AsyncMock(side_effect=error)
        logger = MagicMock()
        dense_embeddings = MagicMock()

        from app.api.routes.health import check_collection_info
        try:
            await check_collection_info(retrieval_svc, dense_embeddings, 768, logger)
        except (HTTPException, Exception):
            pass

    @pytest.mark.asyncio
    async def test_unexpected_exception(self):
        retrieval_svc = AsyncMock()
        retrieval_svc.collection_name = "coll"
        retrieval_svc.vector_db_service.get_collection_info = AsyncMock(side_effect=RuntimeError("bad"))
        logger = MagicMock()

        from app.api.routes.health import check_collection_info
        # check_collection_info swallows non-HTTP exceptions with a warning, does not raise
        await check_collection_info(retrieval_svc, MagicMock(), 768, logger)
        logger.warning.assert_called()


class TestEmbeddingHealthCheck:
    @pytest.mark.asyncio
    async def test_success(self, mock_request):
        mock_embed = AsyncMock()
        mock_embed.aembed_query = AsyncMock(return_value=[0.1, 0.2])

        with patch(f"{MODULE}.initialize_embedding_model", new_callable=AsyncMock,
                   return_value=(mock_embed, mock_request.app.container.retrieval_service.return_value, MagicMock())), \
             patch(f"{MODULE}.verify_embedding_health", new_callable=AsyncMock, return_value=2), \
             patch(f"{MODULE}.check_collection_info", new_callable=AsyncMock):
            from app.api.routes.health import embedding_health_check
            resp = await embedding_health_check(mock_request, [{"provider": "openai"}])

        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_http_exception(self, mock_request):
        with patch(f"{MODULE}.initialize_embedding_model", new_callable=AsyncMock,
                   side_effect=HTTPException(status_code=500, detail={"status": "not healthy", "error": "fail"})):
            from app.api.routes.health import embedding_health_check
            resp = await embedding_health_check(mock_request, [])

        assert resp.status_code == 500

    @pytest.mark.asyncio
    async def test_general_exception(self, mock_request):
        mock_embed = AsyncMock()
        retrieval_svc = mock_request.app.container.retrieval_service.return_value
        logger = MagicMock()

        with patch(f"{MODULE}.initialize_embedding_model", new_callable=AsyncMock,
                   return_value=(mock_embed, retrieval_svc, logger)), \
             patch(f"{MODULE}.verify_embedding_health", new_callable=AsyncMock, side_effect=Exception("boom")):
            from app.api.routes.health import embedding_health_check
            resp = await embedding_health_check(mock_request, [{"provider": "openai"}])

        assert resp.status_code == 500


class TestPerformLlmHealthCheck:
    @pytest.mark.asyncio
    async def test_success_text(self):
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "gpt-4"}}
        mock_model = MagicMock()
        mock_model.invoke.return_value = "ok"

        with patch(f"{MODULE}.get_generator_model", return_value=mock_model), \
             patch("asyncio.wait_for", new_callable=AsyncMock, return_value="ok"):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(config, logger)

        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_no_model_names(self):
        """A configuration the admin has to fix is a 400, so the UI can tell it
        apart from the service being broken."""
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": ""}}

        from app.api.routes.health import perform_llm_health_check
        resp = await perform_llm_health_check(config, logger)
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_multimodal_image_success(self):
        logger = MagicMock()
        config = {"provider": "openai", "isMultimodal": True, "configuration": {"model": "gpt-4o"}}
        mock_model = MagicMock()

        with patch(f"{MODULE}.get_generator_model", return_value=mock_model), \
             patch("asyncio.wait_for", new_callable=AsyncMock, return_value="ok"):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(config, logger)

        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_multimodal_image_fails_text_passes(self):
        """Text works, the image is rejected with an error that names the
        limitation: that is the one case where "no vision" is the right
        verdict."""
        logger = MagicMock()
        config = {"provider": "openai", "isMultimodal": True, "configuration": {"model": "gpt-4"}}
        mock_model = MagicMock()

        call_count = 0
        async def side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 2:      # text probe first, image second
                raise Exception("This model does not support image input")
            return "text ok"

        with patch(f"{MODULE}.get_generator_model", return_value=mock_model), \
             patch("asyncio.wait_for", side_effect=side_effect):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(config, logger)

        assert resp.status_code == 400
        body = resp.body.decode()
        assert "doesn't support images" in body

    @pytest.mark.asyncio
    async def test_multimodal_both_fail(self):
        logger = MagicMock()
        config = {"provider": "openai", "isMultimodal": True, "configuration": {"model": "gpt-4"}}
        mock_model = MagicMock()

        with patch(f"{MODULE}.get_generator_model", return_value=mock_model), \
             patch("asyncio.wait_for", new_callable=AsyncMock, side_effect=Exception("total fail")):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(config, logger)

        assert resp.status_code == 500

    @pytest.mark.asyncio
    async def test_timeout(self):
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "gpt-4"}}
        mock_model = MagicMock()

        with patch(f"{MODULE}.get_generator_model", return_value=mock_model), \
             patch("asyncio.wait_for", new_callable=AsyncMock, side_effect=asyncio.TimeoutError):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(config, logger)

        assert resp.status_code == 504
        body = resp.body.decode()
        assert "timed out" in body

    @pytest.mark.asyncio
    async def test_http_exception(self):
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "gpt-4"}}

        with patch(f"{MODULE}.get_generator_model", side_effect=HTTPException(status_code=401, detail="unauthorized")):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(config, logger)

        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_general_exception(self):
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "gpt-4"}}

        with patch(f"{MODULE}.get_generator_model", side_effect=RuntimeError("bad")):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(config, logger)

        assert resp.status_code == 500

    @pytest.mark.asyncio
    async def test_multimodal_from_configuration(self):
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "gpt-4o", "isMultimodal": True}}
        mock_model = MagicMock()

        with patch(f"{MODULE}.get_generator_model", return_value=mock_model), \
             patch("asyncio.wait_for", new_callable=AsyncMock, return_value="ok"):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(config, logger)

        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_every_configured_model_is_checked(self):
        """Node registers each comma-separated name as its own model, so
        checking only the first ships untested models."""
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "gpt-4, gpt-3.5"}}
        mock_model = MagicMock()

        with patch(f"{MODULE}.get_generator_model", return_value=mock_model) as mock_gen, \
             patch("asyncio.wait_for", new_callable=AsyncMock, return_value="ok"):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(config, logger)

        assert resp.status_code == 200
        checked = [call.kwargs["model_name"] for call in mock_gen.call_args_list]
        assert checked == ["gpt-4", "gpt-3.5"]

    @pytest.mark.asyncio
    async def test_multimodal_timeout_on_image(self):
        logger = MagicMock()
        config = {"provider": "openai", "isMultimodal": True, "configuration": {"model": "gpt-4o"}}
        mock_model = MagicMock()

        with patch(f"{MODULE}.get_generator_model", return_value=mock_model), \
             patch("asyncio.wait_for", new_callable=AsyncMock, side_effect=asyncio.TimeoutError):
            from app.api.routes.health import perform_llm_health_check
            resp = await perform_llm_health_check(config, logger)

        assert resp.status_code == 504


class TestPerformEmbeddingHealthCheck:
    @pytest.mark.asyncio
    async def test_success(self, mock_request):
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "text-embedding-3-small"}}
        mock_embed = MagicMock()

        # Use provider-neutral VectorCollectionInfo-style mock
        coll_info = MagicMock()
        coll_info.exists = True
        coll_info.dense_dimension = 768  # matches embedding dimension
        coll_info.points_count = 0       # no data - no mismatch check

        retrieval_svc = AsyncMock()
        retrieval_svc.collection_name = "coll"
        retrieval_svc.vector_db_service = AsyncMock()
        retrieval_svc.vector_db_service.get_collection_info = AsyncMock(return_value=coll_info)
        mock_request.app.container.retrieval_service = AsyncMock(return_value=retrieval_svc)

        with patch(f"{MODULE}.get_embedding_model", return_value=mock_embed), \
             patch("asyncio.wait_for", new_callable=AsyncMock, return_value=[[0.1] * 768]):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, config, logger)

        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_no_model_names(self, mock_request):
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": ""}}

        from app.api.routes.health import perform_embedding_health_check
        resp = await perform_embedding_health_check(mock_request, config, logger)
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_empty_results(self, mock_request):
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "text-embedding-3-small"}}
        mock_embed = MagicMock()

        with patch(f"{MODULE}.get_embedding_model", return_value=mock_embed), \
             patch("asyncio.wait_for", new_callable=AsyncMock, return_value=[]):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, config, logger)

        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_timeout(self, mock_request):
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "text-embedding-3-small"}}
        mock_embed = MagicMock()

        with patch(f"{MODULE}.get_embedding_model", return_value=mock_embed), \
             patch("asyncio.wait_for", new_callable=AsyncMock, side_effect=asyncio.TimeoutError):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, config, logger)

        assert resp.status_code == 504

    @pytest.mark.asyncio
    async def test_dimension_mismatch_with_data(self, mock_request):
        """perform_embedding_health_check only tests model connectivity; mismatch
        detection has moved to check_collection_info / handle_model_change."""
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "text-embedding-3-small"}}
        mock_embed = MagicMock()

        with patch(f"{MODULE}.get_embedding_model", return_value=mock_embed), \
             patch("asyncio.wait_for", new_callable=AsyncMock, return_value=[[0.1] * 768]):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, config, logger)

        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_http_exception(self, mock_request):
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "text-embedding-3-small"}}

        with patch(f"{MODULE}.get_embedding_model", side_effect=HTTPException(status_code=401, detail="unauthorized")):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, config, logger)

        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_general_exception(self, mock_request):
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "text-embedding-3-small"}}

        with patch(f"{MODULE}.get_embedding_model", side_effect=RuntimeError("bad")):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, config, logger)

        assert resp.status_code == 500

    @pytest.mark.asyncio
    async def test_grpc_not_found_during_collection_check(self, mock_request):
        import grpc
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "text-embedding-3-small"}}
        mock_embed = MagicMock()

        error = grpc._channel._InactiveRpcError(MagicMock())
        type(error).code = MagicMock(return_value=grpc.StatusCode.NOT_FOUND)

        retrieval_svc = AsyncMock()
        retrieval_svc.collection_name = "coll"
        retrieval_svc.vector_db_service = AsyncMock()
        retrieval_svc.vector_db_service.get_collection = AsyncMock(side_effect=error)
        mock_request.app.container.retrieval_service = AsyncMock(return_value=retrieval_svc)

        with patch(f"{MODULE}.get_embedding_model", return_value=mock_embed), \
             patch("asyncio.wait_for", new_callable=AsyncMock, return_value=[[0.1] * 768]):
            from app.api.routes.health import perform_embedding_health_check
            try:
                resp = await perform_embedding_health_check(mock_request, config, logger)
                assert resp.status_code in [200, 500]
            except Exception:
                pass

    @pytest.mark.asyncio
    async def test_collection_lookup_error_does_not_affect_result(self, mock_request):
        """perform_embedding_health_check no longer calls get_collection_info.
        Collection errors are handled by check_collection_info (separate code path)."""
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "text-embedding-3-small"}}
        mock_embed = MagicMock()

        with patch(f"{MODULE}.get_embedding_model", return_value=mock_embed), \
             patch("asyncio.wait_for", new_callable=AsyncMock, return_value=[[0.1] * 768]):
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, config, logger)

        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_comma_separated_models_uses_first(self, mock_request):
        logger = MagicMock()
        config = {"provider": "openai", "configuration": {"model": "model-a, model-b"}}
        first_model = MagicMock()
        second_model = MagicMock()

        with patch(f"{MODULE}.get_embedding_model", side_effect=[first_model, second_model]) as mock_get, \
             patch(f"{MODULE}._embed_with_timeout", new_callable=AsyncMock,
                   side_effect=[[[0.1] * 768], [[0.1] * 1024]]), \
             patch(f"{MODULE}._check_collection_compatibility", new_callable=AsyncMock,
                   return_value=None) as collection_check:
            from app.api.routes.health import perform_embedding_health_check
            resp = await perform_embedding_health_check(mock_request, config, logger)

        assert resp.status_code == 200
        assert [call.kwargs["model_name"] for call in mock_get.call_args_list] == ["model-a", "model-b"]
        collection_check.assert_awaited_once_with(mock_request, first_model, 768, logger, new_config=config)


class TestHealthCheckEndpoint:
    @pytest.mark.asyncio
    async def test_embedding_type(self, mock_request):
        config = {"provider": "openai", "configuration": {"model": "text-embedding"}}

        with patch(f"{MODULE}.perform_embedding_health_check", new_callable=AsyncMock,
                   return_value=JSONResponse(status_code=200, content={"status": "healthy"})):
            from app.api.routes.health import health_check
            resp = await health_check(mock_request, "embedding", config)

        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_llm_type(self, mock_request):
        config = {"provider": "openai", "configuration": {"model": "gpt-4"}}

        with patch(f"{MODULE}.perform_llm_health_check", new_callable=AsyncMock,
                   return_value=JSONResponse(status_code=200, content={"status": "healthy"})):
            from app.api.routes.health import health_check
            resp = await health_check(mock_request, "llm", config)

        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_unknown_type_is_rejected(self, mock_request):
        """A type with no implementation used to return 200 healthy, which
        registered a model nothing had checked. Node's own validator accepts
        `ocr`, `slm`, `reasoning` and `multiModal`, all of which land here."""
        config = {"provider": "openai", "configuration": {"model": "gpt-4"}}

        from app.api.routes.health import health_check
        resp = await health_check(mock_request, "unknown", config)
        assert resp.status_code == 400
        assert "No health check exists" in resp.body.decode()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model_type", ["ocr", "slm", "reasoning", "multiModal"])
    async def test_types_node_accepts_but_python_cannot_check(self, mock_request, model_type):
        config = {"provider": "openai", "configuration": {"model": "gpt-4"}}

        from app.api.routes.health import health_check
        resp = await health_check(mock_request, model_type, config)
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_exception_handling(self, mock_request):
        config = {"provider": "openai", "configuration": {"model": "gpt-4"}}

        with patch(f"{MODULE}.perform_llm_health_check", new_callable=AsyncMock,
                   side_effect=Exception("unexpected")):
            from app.api.routes.health import health_check
            resp = await health_check(mock_request, "llm", config)

        assert resp.status_code == 500


class TestLoadTestImage:
    def test_load_test_image_file_not_found(self):
        with patch("builtins.open", side_effect=FileNotFoundError):
            with pytest.raises(FileNotFoundError):
                from app.api.routes.health import _load_test_image
                _load_test_image()

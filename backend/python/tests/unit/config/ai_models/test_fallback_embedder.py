"""With no embedding model saved, every place that picks the embedder picks the same fallback: BAAI/bge-m3 on an install
held to a Private mode (``PIPESHUB_AI_MODE`` = cpu, gpu_small or gpu_large), else BAAI/bge-large-en-v1.5, exactly as
before (existing indexes were built with it). A saved entry always wins. An index built with the other model is refused
on write and on search, never searched with the wrong vectors."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.vector_db.embedder_fingerprint import EmbedderMismatchError
from app.services.vector_db.strategy import QueryContext, RecordContext
from app.utils.embedding_server_client import embedding_server_auth_headers

# Literals, not the constants: the cloud answer must stay byte-identical to what it was before this rule.
LARGE = "BAAI/bge-large-en-v1.5"
M3 = "BAAI/bge-m3"
FLOORS = [("cpu", M3), ("gpu_small", M3), ("gpu_large", M3), (None, LARGE), ("", LARGE), ("cloud", LARGE)]


@pytest.fixture(params=FLOORS, ids=[f"{floor!r}->{model}" for floor, model in FLOORS])
def fallback(request, monkeypatch) -> str:
    """Sets the deployment's floor; the model the app must fall back to under it."""
    floor, model = request.param
    if floor is None:
        monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
    else:
        monkeypatch.setenv("PIPESHUB_AI_MODE", floor)
    return model


def test_the_rule(fallback) -> None:
    from app.config.constants.ai_models import fallback_embedding_model

    assert fallback_embedding_model() == fallback


def test_a_floor_that_names_no_mode_is_refused_not_read_as_cloud(monkeypatch) -> None:
    from app.ai_mode.contract import InvalidAiModeEnv
    from app.config.constants.ai_models import embedder_in_use

    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpuu")
    with pytest.raises(InvalidAiModeEnv):
        embedder_in_use({})


@pytest.mark.parametrize(
    "settings",
    [None, {}, {"embedding": []}, {"embedding": [{"provider": "default", "isDefault": True}]}],
    ids=["unreadable", "none-saved", "empty", "entry-without-model"],
)
def test_with_nothing_saved_the_app_embeds_with_the_fallback(fallback, settings) -> None:
    from app.config.constants.ai_models import embedder_in_use

    assert embedder_in_use(settings) == ("default", fallback)


@pytest.mark.parametrize(
    ("settings", "used"),
    [
        ({"embedding": [{"provider": "default", "isDefault": True, "configuration": {"model": LARGE}}]}, ("default", LARGE)),
        ({"embedding": [{"provider": "default", "isDefault": True, "configuration": {"model": M3}}]}, ("default", M3)),
        ({"embedding": [{"provider": "openAI", "isDefault": True, "configuration": {"model": "x"}}]}, ("openAI", "x")),
    ],
    ids=["saved-large", "saved-m3", "hosted"],
)
def test_a_saved_entry_wins_in_every_mode(fallback, settings, used) -> None:
    from app.config.constants.ai_models import embedder_in_use

    assert embedder_in_use(settings) == used


# --- indexing and query embedding: the client built for the built-in provider -----------------------------------


def test_indexing_and_query_build_the_fallback_when_nothing_is_saved(fallback) -> None:
    """``build_embeddings(config_service, None)`` (indexing, query, entities, health) builds this client."""
    from app.utils import aimodels

    with (
        patch.object(aimodels, "get_embedding_server_embeddings", side_effect=lambda name: name),
        patch.object(aimodels, "_decorate_embeddings", side_effect=lambda client, provider, model, config: (client, model, config)),
    ):
        assert aimodels.get_default_embedding_model() == (fallback, fallback, {"configuration": {"model": fallback}})
        assert aimodels._get_embedding_model_impl("default", {"configuration": {"model": LARGE}}) == LARGE


def test_the_embedding_server_client_asks_for_the_fallback_when_given_no_model(fallback) -> None:
    from app.utils.embedding_server_client import EmbeddingServerEmbeddings

    assert EmbeddingServerEmbeddings().model == fallback
    assert EmbeddingServerEmbeddings(model=LARGE).model == LARGE


@pytest.mark.parametrize("stored", [{}, RuntimeError("store down")], ids=["none-saved", "unreadable"])
async def test_search_names_the_fallback_as_the_model_in_use(fallback, stored) -> None:
    from app.modules.retrieval.retrieval_service import RetrievalService

    config = MagicMock(close=AsyncMock())
    config.get_config = AsyncMock(side_effect=stored) if isinstance(stored, Exception) else AsyncMock(return_value=stored)
    service = SimpleNamespace(config_service=config, logger=logging.getLogger("fallback-test"))
    assert await RetrievalService.get_current_embedding_model_name(service) == fallback  # type: ignore[arg-type]


async def test_the_entity_index_is_stamped_with_the_fallback(fallback) -> None:
    from app.modules.transformers import entity_vectorstore as module

    store = module.EntityVectorStore(logging.getLogger("fallback-test"), MagicMock(), MagicMock())
    with (
        patch.object(module, "build_embeddings", AsyncMock(return_value=MagicMock())),
        patch.object(store, "_embedding_dimension", AsyncMock(return_value=4)),
        patch.object(module, "get_default_sparse_embedder", AsyncMock(return_value=AsyncMock())),
    ):
        await store._init_embeddings(None)
    assert store._model_id == f"default:{fallback}"


async def test_an_index_with_no_recorded_model_is_judged_as_the_legacy_default(fallback) -> None:
    from app.services.messaging import precision_runtime

    registry = MagicMock()
    registry.list_managed_collections = AsyncMock(return_value=[SimpleNamespace(name="records", embedding_model=None)])
    guard = MagicMock()
    guard.per_org_spaces.return_value = False
    guard.standing_for_read = AsyncMock(return_value=SimpleNamespace(precision="fp32"))
    with patch.object(precision_runtime, "PrecisionGuard", return_value=guard):
        verdict = precision_runtime.build_precision_verdict(MagicMock(), registry, MagicMock(), MagicMock(), logging.getLogger("t"))
        (index,) = await verdict._indexes()
    # Only the legacy default could have built it (see the dimension-safety tests below), whatever the floor.
    assert index.model == LARGE


# --- the embedding server: warm-up, keep-loaded, what it lists ----------------------------------------------------


@pytest.mark.parametrize("stored", [{}, {"embedding": []}], ids=["none-saved", "empty"])
async def test_the_embedding_server_warms_and_keeps_the_fallback(fallback, stored) -> None:
    from app.embedding_main import _local_model_in_use, _saved_local_model

    config = MagicMock(close=AsyncMock())
    config.get_config = AsyncMock(return_value=stored)
    assert await _local_model_in_use(config)
    assert await _saved_local_model(config) == fallback


async def test_the_embedding_server_names_the_fallback_while_nothing_is_loaded(fallback) -> None:
    import json

    import app.embedding_main as em
    from app.embedding_main import EncodeGate

    manager = MagicMock(spec=em.ModelManager)
    manager.list_loaded_models.return_value = []
    manager.encode_gate_stats.return_value = EncodeGate(2, 1).stats()
    with patch.object(em, "model_manager", manager):
        listed = await em.list_models()
        health = await em.health_check()
    assert [item.id for item in listed.data] == [fallback]
    assert json.loads(health.body)["default_model"] == fallback


# --- prefetch: what --check and the fetch cover -------------------------------------------------------------------


@pytest.mark.parametrize("stored", [{}, TimeoutError("store not started")], ids=["none-saved", "unreadable"])
def test_the_prefetch_covers_the_fallback(fallback, stored, monkeypatch) -> None:
    from app.ai_mode import prefetch

    def read() -> object:
        if isinstance(stored, BaseException):
            raise stored
        return stored

    monkeypatch.setattr(prefetch, "_saved_settings", read)
    monkeypatch.setattr(prefetch, "ocr_gaps", list)  # the OCR models are the prefetch tests' (tests/unit/ai_mode)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    assert prefetch.embedder() == fallback
    with patch.object(prefetch, "fetch") as fetch, patch.object(prefetch, "missing", return_value=[]) as check:
        assert prefetch.main([]) == 0
    # bge-m3 is already in the pinned set: nothing extra to download. bge-large (cloud) is fetched besides.
    fetch.assert_called_once_with(() if fallback == M3 else (LARGE,))
    check.assert_called_once_with(fallback)


# --- dimension safety: both are 1024-d, so only the recorded model tells the indexes apart -------------------------


def _fallback_client_model() -> str:
    """The model name the indexing and query paths record and compare: the built client's own."""
    from app.utils import aimodels

    with patch.object(aimodels, "_decorate_embeddings", side_effect=lambda client, *_: client):
        return aimodels.get_default_embedding_model().model


@pytest.mark.parametrize("built_with", [LARGE, M3])
async def test_an_index_built_with_the_other_fallback_is_refused_not_searched(fallback, built_with) -> None:
    from tests.unit.services.vector_db.test_embedder_fingerprint import (
        _registry_holding,
    )

    registry = await _registry_holding(built_with, points=500)
    model = _fallback_client_model()
    assert model == fallback
    if built_with == fallback:
        assert await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=model)) == ["records"]
        await registry._record_in_manifest("records", RecordContext(org_id="o", embedding_model=model), 1024)
        return
    with pytest.raises(EmbedderMismatchError):
        await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=model))
    with pytest.raises(EmbedderMismatchError):
        await registry._record_in_manifest("records", RecordContext(org_id="o", embedding_model=model), 1024)
    assert (await registry.manifest_store.get("records", fresh=True)).embedding_model == built_with


# --- discovery: the model list the add-model dialog, the API and MCP show for the built-in provider -------------


async def test_discovery_offers_the_fallback_for_the_built_in_provider(fallback) -> None:
    from app.services.ai_models.discovery.strategies import build_registry

    models, _ = await build_registry()["default"].list_models({}, None, None)
    assert [(m.id, m.capabilities) for m in models] == [(fallback, ["embedding"])]


# --- an index written before models were recorded: built by the legacy default, never a wildcard under a Private floor


async def _unrecorded(points: int, *, in_manifest: bool = True):  # noqa: ANN202
    """A 1024-d collection of ``points`` whose manifest entry names no model (or that has no entry)."""
    from app.services.vector_db.collection_manifest import ManagedCollection
    from app.services.vector_db.models import VectorCollectionInfo
    from tests.unit.services.vector_db.test_collection_registry import (
        _make_registry,
        _make_vdb,
    )

    vdb = _make_vdb(exists=True, dimension=1024)
    vdb.get_collection_info = AsyncMock(return_value=VectorCollectionInfo(
        name="records", exists=True, dense_dimension=1024, points_count=points,
    ))
    registry = _make_registry(vector_db_service=vdb)
    if in_manifest:
        await registry.manifest_store.record(ManagedCollection(
            name="records", collection_type="records", embedding_dimension=1024, strategy_name="single",
        ))
    return registry


async def _stored_model(registry) -> str | None:
    entry = await registry.manifest_store.get("records", fresh=True)
    return entry.embedding_model if entry else None


@pytest.mark.parametrize("in_manifest", [True, False], ids=["unnamed-entry", "no-entry"])
async def test_an_unrecorded_index_is_refused_not_relabelled_by_the_private_fallback(monkeypatch, in_manifest) -> None:
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    registry = await _unrecorded(500, in_manifest=in_manifest)
    model = _fallback_client_model()
    assert model == M3
    if in_manifest:
        with pytest.raises(EmbedderMismatchError):
            await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=model))
    with pytest.raises(EmbedderMismatchError):
        await registry._record_in_manifest("records", RecordContext(org_id="o", embedding_model=model), 1024)
    assert await _stored_model(registry) is None


@pytest.mark.parametrize("model", [LARGE, "bge-large-en-v1.5"])
async def test_an_unrecorded_index_keeps_working_with_the_legacy_default_under_a_private_floor(monkeypatch, model) -> None:
    """A Private install that saved bge-large explicitly reads and writes the index it built before recording."""
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    registry = await _unrecorded(500)
    assert await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=model)) == ["records"]
    await registry._record_in_manifest("records", RecordContext(org_id="o", embedding_model=model), 1024)
    assert await _stored_model(registry) == model


async def test_an_empty_unrecorded_index_takes_the_private_fallback(monkeypatch) -> None:
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    registry = await _unrecorded(0)
    await registry._record_in_manifest("records", RecordContext(org_id="o", embedding_model=M3), 1024)
    assert await _stored_model(registry) == M3


@pytest.mark.parametrize("floor", [None, "", "cloud"])
@pytest.mark.parametrize("model", [LARGE, "text-embedding-3-small"], ids=["nothing-saved", "saved-hosted"])
@pytest.mark.parametrize("in_manifest", [True, False], ids=["unnamed-entry", "no-entry"])
async def test_golden_cloud_an_index_from_before_recording_is_searched_and_named_by_its_next_write(
    monkeypatch, floor, model, in_manifest
) -> None:
    """Today's behaviour on a cloud install, unchanged: whatever embedder it uses, the next write names the index."""
    if floor is None:
        monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
    else:
        monkeypatch.setenv("PIPESHUB_AI_MODE", floor)
    registry = await _unrecorded(500, in_manifest=in_manifest)
    if in_manifest:
        assert await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=model)) == ["records"]
    await registry._record_in_manifest("records", RecordContext(org_id="o", embedding_model=model), 1024)
    assert await _stored_model(registry) == model


# --- a floor that names no mode: a clear refusal, not a traceback --------------------------------------------------


def test_the_prefetch_check_refuses_an_invalid_floor_with_the_reason(monkeypatch, capsys) -> None:
    from app.ai_mode import prefetch

    monkeypatch.setenv("PIPESHUB_AI_MODE", "bogus")
    monkeypatch.setattr(prefetch, "_saved_settings", dict)  # nothing saved: the fallback is needed
    with patch.object(prefetch, "missing", return_value=[]) as check, patch.object(prefetch, "fetch") as fetch:
        assert prefetch.main(["--check"]) == 1
        assert prefetch.main([]) == 1
    check.assert_not_called()
    fetch.assert_not_called()
    err = capsys.readouterr().err
    assert "PIPESHUB_AI_MODE='bogus' is not a mode" in err
    assert "Traceback" not in err


async def test_the_embedding_server_answers_an_invalid_floor_with_the_reason(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    import app.embedding_main as em
    from app.embedding_main import EncodeGate

    manager = MagicMock(spec=em.ModelManager)
    manager.list_loaded_models.return_value = []
    manager.encode_gate_stats.return_value = EncodeGate(2, 1).stats()
    monkeypatch.setenv("PIPESHUB_AI_MODE", "bogus")
    with (
        patch.object(em, "model_manager", manager),
        patch.object(em, "_local_model_in_use", AsyncMock(return_value=False)),
        patch.object(em, "_warm_local_reranker", AsyncMock()),
        patch.object(em, "logger") as logger,
        TestClient(em.app, raise_server_exceptions=False, headers=embedding_server_auth_headers()) as client,
    ):
        answers = [client.get("/health"), client.get("/v1/models")]
    for answer in answers:
        assert answer.status_code == 503
        assert answer.json()["error"] == "PIPESHUB_AI_MODE='bogus' is not a mode: use cloud, cpu, gpu_small or gpu_large, or leave it empty"
        assert answer.json()["reason_code"] == "invalid_ai_mode_env"
    logger.exception.assert_not_called()


# --- the warm-up target when a saved local entry is not the built-in provider's ------------------------------------


@pytest.mark.parametrize("provider", ["sentenceTransformers", "huggingFace"])
def test_a_saved_local_entry_of_another_provider_is_the_model_warmed_and_prefetched(fallback, provider, monkeypatch) -> None:
    """The bundled server runs that entry's model, so the warm-up loads it (never the fallback, which the install does
    not use: RAM held for nothing), and the Private-mode prefetch fetches the same model."""
    from fastapi.testclient import TestClient

    import app.embedding_main as em
    from app.ai_mode import prefetch
    from app.embedding_main import EncodeGate

    settings = {"embedding": [{"provider": provider, "isDefault": True, "configuration": {"model": "org/st-model"}}]}
    config = MagicMock(close=AsyncMock())
    config.get_config = AsyncMock(return_value=settings)
    manager = MagicMock(spec=em.ModelManager)
    manager.list_loaded_models.return_value = []
    manager.encode_gate_stats.return_value = EncodeGate(2, 1).stats()
    manager.warmup = AsyncMock()
    with (
        patch.object(em, "model_manager", manager),
        patch.object(em, "ConfigurationService", return_value=config),
        patch.object(em, "EncryptedKeyValueStore", MagicMock()),
        patch.object(em, "_warm_local_reranker", AsyncMock()),
        TestClient(em.app, headers=embedding_server_auth_headers()),
    ):
        pass
    manager.warmup.assert_awaited_once_with("org/st-model")
    monkeypatch.setattr(prefetch, "_saved_settings", lambda: settings)
    assert prefetch.embedder() == "org/st-model"


def test_a_settings_read_lost_after_local_was_decided_warms_the_floors_fallback(fallback) -> None:
    """The warm-up reads the settings twice; a second read that fails falls back to the floor's model, never bge-large
    under a Private floor."""
    from fastapi.testclient import TestClient

    import app.embedding_main as em
    from app.embedding_main import EncodeGate

    config = MagicMock(close=AsyncMock())
    config.get_config = AsyncMock(side_effect=[{}, RuntimeError("store down")])
    manager = MagicMock(spec=em.ModelManager)
    manager.list_loaded_models.return_value = []
    manager.encode_gate_stats.return_value = EncodeGate(2, 1).stats()
    manager.warmup = AsyncMock()
    with (
        patch.object(em, "model_manager", manager),
        patch.object(em, "ConfigurationService", return_value=config),
        patch.object(em, "EncryptedKeyValueStore", MagicMock()),
        patch.object(em, "_warm_local_reranker", AsyncMock()),
        TestClient(em.app, headers=embedding_server_auth_headers()),
    ):
        pass
    manager.warmup.assert_awaited_once_with(fallback)


def _fresh_install():  # noqa: ANN202
    """Nothing indexed yet: no manifest entry and no collection."""
    from app.services.vector_db.models import VectorCollectionInfo
    from tests.unit.services.vector_db.test_collection_registry import (
        _make_registry,
        _make_vdb,
    )

    vdb = _make_vdb(exists=False)
    vdb.collection_exists = AsyncMock(return_value=False)
    vdb.get_collection_info = AsyncMock(return_value=VectorCollectionInfo(
        name="records", exists=False, dense_dimension=None, points_count=0,
    ))
    return _make_registry(vector_db_service=vdb)


@pytest.mark.parametrize("floor", ["cpu", None])
async def test_a_fresh_install_searches_before_anything_is_indexed(monkeypatch, floor) -> None:
    """The first chat can come while the first documents are still indexing: no results, not a mismatch error."""
    if floor:
        monkeypatch.setenv("PIPESHUB_AI_MODE", floor)
    else:
        monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
    registry = _fresh_install()
    assert await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=M3 if floor else LARGE)) == []


async def test_an_empty_unrecorded_index_is_searched_under_a_private_floor(monkeypatch) -> None:
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    registry = await _unrecorded(0)
    assert await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=M3)) == ["records"]


async def test_a_fresh_install_first_write_names_the_index_then_search_runs(monkeypatch) -> None:
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    registry = _fresh_install()
    await registry._record_in_manifest("records", RecordContext(org_id="o", embedding_model=M3), 1024)
    assert await _stored_model(registry) == M3
    assert await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=M3)) == []

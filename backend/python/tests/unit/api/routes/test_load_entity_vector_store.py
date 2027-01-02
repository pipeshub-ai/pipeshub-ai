"""``load_entity_vector_store``: the one loader both chat routes use for the
optional store behind the knowledge-graph entity tools."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.routes.chatbot import load_entity_vector_store, warm_up_entity_vector_store
from app.services.model_identity.call_context import ModelCallContext, peek_call_context
from app.services.model_identity.principal import PrincipalKind
from app.services.model_identity.workload import Workload
from tests.support.log_capture import logged_line, warnings_of
from tests.support.provider_errors import openai_error


def _store(*, collection: bool = True) -> MagicMock:
    store = MagicMock()
    store.collection_exists = AsyncMock(return_value=collection)
    store.embedding_fingerprint = AsyncMock(return_value="azureOpenAI:model:1536")
    return store


class TestLoadEntityVectorStore:
    @pytest.mark.asyncio
    async def test_awaitable_provider_is_awaited(self) -> None:
        store = _store()
        container = MagicMock(entity_vector_store=AsyncMock(return_value=store))
        assert await load_entity_vector_store(container, MagicMock(), "org-1") is store

    @pytest.mark.asyncio
    async def test_sync_provider_result_is_used_as_is(self) -> None:
        """A non-awaitable provider result used to read as "no store"."""
        store = _store()
        container = MagicMock(entity_vector_store=MagicMock(return_value=store))
        assert await load_entity_vector_store(container, MagicMock(), "org-1") is store

    @pytest.mark.asyncio
    async def test_existence_is_checked_for_the_callers_org(self) -> None:
        """Each org has its own collection; another org's must not grant the tools."""
        store = _store()
        container = MagicMock(entity_vector_store=AsyncMock(return_value=store))
        await load_entity_vector_store(container, MagicMock(), "org-1")
        store.collection_exists.assert_awaited_once_with("org-1")

    @pytest.mark.asyncio
    async def test_no_entities_collection_hides_the_tools(self) -> None:
        """Nothing indexed yet: the tools could only come back empty, and
        their schemas and prompt paragraph cost every request."""
        container = MagicMock(entity_vector_store=AsyncMock(return_value=_store(collection=False)))
        assert await load_entity_vector_store(container, MagicMock(), "org-1") is None

    @pytest.mark.asyncio
    async def test_a_failing_provider_is_none_and_logged(self) -> None:
        logger = MagicMock()
        container = MagicMock(entity_vector_store=AsyncMock(side_effect=RuntimeError("vector db down")))
        assert await load_entity_vector_store(container, logger, "org-1") is None
        logger.warning.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_provider_is_none(self) -> None:
        container = MagicMock(spec=[])
        assert await load_entity_vector_store(container, MagicMock(), "org-1") is None

    @pytest.mark.asyncio
    async def test_get_services_does_not_touch_the_vector_db(self, monkeypatch) -> None:
        """Fifteen agent routes share get_services; only chat needs the store,
        and loading it is a vector-DB round trip."""
        import inspect

        from app.api.routes import agent as agent_routes

        loader = AsyncMock(return_value="store")
        monkeypatch.setattr(agent_routes, "load_entity_vector_store", loader)
        container = MagicMock()
        container.retrieval_service = AsyncMock()
        container.graph_provider = AsyncMock()

        services = await agent_routes.get_services(MagicMock(app=MagicMock(container=container)))

        assert "entity_vector_store" not in services
        loader.assert_not_awaited()
        assert "await load_entity_vector_store(" in inspect.getsource(agent_routes._chat_stream)


class TestWarmUpEntityVectorStore:
    @pytest.mark.asyncio
    async def test_loads_the_models(self) -> None:
        store = _store()
        await warm_up_entity_vector_store(MagicMock(entity_vector_store=AsyncMock(return_value=store)), MagicMock())
        store.embedding_fingerprint.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_models_load_as_the_services_own_work(self) -> None:
        """The load has no org; unbound, it would read as a request that lost its org."""
        seen: list[ModelCallContext | None] = []
        store = _store()
        store.embedding_fingerprint.side_effect = lambda: seen.append(peek_call_context())

        await warm_up_entity_vector_store(MagicMock(entity_vector_store=AsyncMock(return_value=store)), MagicMock())

        assert [(c.workload, c.principal.kind, c.principal.org_id) for c in seen if c] == [
            (Workload.SYSTEM, PrincipalKind.SERVICE, ""),
        ]
        assert peek_call_context() is None

    @pytest.mark.asyncio
    async def test_no_entities_collection_is_not_initialised(self) -> None:
        """Initialising creates a missing collection, which would turn on
        tools that can only come back empty."""
        store = _store(collection=False)
        await warm_up_entity_vector_store(MagicMock(entity_vector_store=AsyncMock(return_value=store)), MagicMock())
        store.embedding_fingerprint.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_load_is_logged_not_raised(self) -> None:
        store = _store()
        store.embedding_fingerprint.side_effect = RuntimeError("embedding API down")
        logger = MagicMock()
        await warm_up_entity_vector_store(MagicMock(entity_vector_store=AsyncMock(return_value=store)), logger)
        assert len(warnings_of(logger)) == 1

    @pytest.mark.asyncio
    async def test_a_refused_model_key_alerts_once_and_other_failures_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        """No retry repairs a refused key: ERROR the first time within the hour, WARNING after, same message."""
        logger = logging.getLogger("test.entity_store_warm_up")
        caplog.set_level(logging.WARNING, logger=logger.name)
        store = _store()
        container = MagicMock(entity_vector_store=AsyncMock(return_value=store))

        # The outage comes first: it must not use up the refused key's alert.
        for failure in (openai_error(500), openai_error(401), openai_error(401)):
            store.embedding_fingerprint.side_effect = failure
            await warm_up_entity_vector_store(container, logger)

        lines = [r for r in caplog.records if r.name == logger.name]
        assert [r.levelno for r in lines] == [logging.WARNING, logging.ERROR, logging.WARNING]
        for line in lines:  # one record per warm-up, each checked by itself: two share a level
            logged_line([line], line.levelno, "Entity vector store warmup failed (a later search retries): ")


class TestTheWarmUpWaitsForTheBundledEmbedder:
    """Started with the stack, the bundled embedding server listens only once its model is loaded: the warm-up waits
    for it quietly instead of logging a warning for each refused connection."""

    @staticmethod
    def _container(store, settings) -> MagicMock:
        config = MagicMock()
        config.get_config = AsyncMock(return_value=settings)
        return MagicMock(entity_vector_store=AsyncMock(return_value=store), config_service=MagicMock(return_value=config))

    @pytest.mark.asyncio
    async def test_it_waits_until_the_server_answers_and_says_so_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.utils import embedding_server_client as client

        order: list[str] = []
        answers = iter([ConnectionError("refused"), ConnectionError("refused"), ConnectionError("refused"), []])

        async def models() -> list[object]:
            answer = next(answers)
            order.append("refused" if isinstance(answer, Exception) else "listening")
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(client, "list_embedding_server_models", models)
        monkeypatch.setattr(client, "SERVER_START_POLL_SECONDS", 0.0)
        store = _store()
        store.embedding_fingerprint.side_effect = lambda: order.append("warmed")
        logger = MagicMock()

        await warm_up_entity_vector_store(self._container(store, {}), logger)

        assert order == ["refused", "refused", "refused", "listening", "warmed"]
        assert warnings_of(logger) == []
        waits = [c for c in logger.info.call_args_list if "embedding_server" in str(c)]
        assert len(waits) == 2  # once when it started waiting, once when the server answered

    @pytest.mark.asyncio
    async def test_the_embedder_is_the_one_start_up_reads_with_no_org_bound(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A build may keep the AI models per org, so the warm-up, which runs with no org bound, asks the start-up reader
        `edition_services` supplies for the embedding models instead of reading the document itself."""
        from app import edition_services
        from app.utils import embedding_server_client as client
        from tests.support.embedding_config import embedding_config

        listing = AsyncMock(return_value=[])
        monkeypatch.setattr(client, "list_embedding_server_models", listing)
        reader = AsyncMock(return_value=[embedding_config("sentenceTransformers", "bge-m3")])
        monkeypatch.setattr(edition_services, "startup_embedding_configs", reader)
        hosted = {"embedding": [{"provider": "openAI", "isDefault": True, "configuration": {"model": "x"}}]}
        container = self._container(_store(), hosted)

        await warm_up_entity_vector_store(container, MagicMock())

        reader.assert_awaited_once_with(container.config_service())
        listing.assert_awaited()

    @pytest.mark.asyncio
    async def test_a_hosted_embedder_is_warmed_without_waiting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.utils import embedding_server_client as client

        listing = AsyncMock(side_effect=ConnectionError("no bundled server"))
        monkeypatch.setattr(client, "list_embedding_server_models", listing)
        store = _store()
        hosted = {"embedding": [{"provider": "openAI", "isDefault": True, "configuration": {"model": "x"}}]}

        await warm_up_entity_vector_store(self._container(store, hosted), MagicMock())

        listing.assert_not_awaited()
        store.embedding_fingerprint.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_server_that_never_answers_ends_the_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.utils import embedding_server_client as client

        monkeypatch.setattr(client, "list_embedding_server_models", AsyncMock(side_effect=ConnectionError("refused")))
        monkeypatch.setattr(client, "SERVER_START_POLL_SECONDS", 0.0)

        assert await client.wait_until_serving(MagicMock(), timeout_s=0.0) is False

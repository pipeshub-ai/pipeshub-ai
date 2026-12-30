"""The embedding-model guard must fail closed.

`check_collection_info` decides whether an embedding-model change is allowed,
and `recreate_collection` then *drops* collections. Treating "could not read
the index state" as "there is no index state" is a fail-open on a destructive
operation: the change is accepted, the collections are dropped, and the corpus
has to be re-indexed from source. Refusing costs a retry.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api.routes.health import (
    CollectionSurveyError,
    check_collection_info,
    recreate_collection,
    survey_managed_collections,
)
from app.services.vector_db.collection_manifest import ManagedCollection
from app.services.vector_db.models import VectorCollectionInfo
from tests.support.vector_db import make_collection_registry


def _retrieval_service(*, registry=None, info=None, info_error=None):
    svc = AsyncMock()
    svc.collection_registry = registry or make_collection_registry("records")
    if info_error is not None:
        svc.vector_db_service.get_collection_info = AsyncMock(side_effect=info_error)
    else:
        svc.vector_db_service.get_collection_info = AsyncMock(
            return_value=info
            or VectorCollectionInfo(
                name="records", exists=True, dense_dimension=1024, points_count=0
            )
        )
    svc.get_current_embedding_model_name = AsyncMock(return_value="model-a")
    svc.get_embedding_model_name = MagicMock(return_value="model-b")
    return svc


class TestSurveyPropagatesFailure:
    @pytest.mark.asyncio
    async def test_unreadable_collection_info_raises_survey_error(self):
        svc = _retrieval_service(info_error=ConnectionError("vector db down"))

        with pytest.raises(CollectionSurveyError):
            await survey_managed_collections(svc, MagicMock())

    @pytest.mark.asyncio
    async def test_unreadable_manifest_raises_survey_error(self):
        registry = make_collection_registry("records")
        registry.list_managed_collections = AsyncMock(
            side_effect=ConnectionError("kv down")
        )
        svc = _retrieval_service(registry=registry)

        with pytest.raises(CollectionSurveyError):
            await survey_managed_collections(svc, MagicMock())

    @pytest.mark.asyncio
    async def test_reads_the_manifest_fresh(self):
        """A cached view could miss a collection another service created since
        this process started, and the guard would wave the change through."""
        registry = make_collection_registry("records")
        svc = _retrieval_service(registry=registry)

        await survey_managed_collections(svc, MagicMock())

        registry.list_managed_collections.assert_awaited_once_with(fresh=True, strict=True)

    @pytest.mark.asyncio
    async def test_a_kv_store_that_cannot_be_read_is_not_an_empty_manifest(self) -> None:
        """With the real registry: its manifest read answers a failed read as
        "empty" unless asked to raise, and "nothing indexed" lets the model
        change through while the records collection still holds vectors."""
        from tests.unit.services.vector_db.test_collection_registry import (
            _make_config_service,
            _make_registry,
            _make_vdb,
        )

        vdb = _make_vdb(exists=True, dimension=1024)
        registry = _make_registry(
            vector_db_service=vdb, config_service=_make_config_service(down=True)
        )
        svc = _retrieval_service(registry=registry)

        with pytest.raises(CollectionSurveyError):
            await survey_managed_collections(svc, MagicMock())
        with pytest.raises(HTTPException) as exc:
            await check_collection_info(svc, MagicMock(), 1536, MagicMock())

        assert exc.value.status_code == 503
        vdb.delete_collection.assert_not_awaited()


class TestGuardFailsClosed:
    @pytest.mark.asyncio
    async def test_survey_failure_rejects_the_model_change(self):
        """Previously swallowed as a warning, letting the change proceed."""
        svc = _retrieval_service(info_error=ConnectionError("vector db down"))

        with pytest.raises(HTTPException) as exc:
            await check_collection_info(svc, MagicMock(), 1024, MagicMock())

        assert exc.value.status_code == 503
        # The Node API relays a 5xx only when it carries ``details``: the sentence and its code reach the admin as error.reason.
        assert exc.value.detail["details"] == {"error_code": "vector_store_unverified", "reason": exc.value.detail["error"]}

    @pytest.mark.asyncio
    async def test_populated_collection_still_rejects_with_400(self):
        svc = _retrieval_service(
            info=VectorCollectionInfo(
                name="records", exists=True, dense_dimension=768, points_count=42
            )
        )

        with pytest.raises(HTTPException) as exc:
            await check_collection_info(svc, MagicMock(), 1024, MagicMock())

        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_empty_collection_allows_the_change(self):
        svc = _retrieval_service(
            info=VectorCollectionInfo(
                name="records", exists=True, dense_dimension=768, points_count=0
            )
        )

        await check_collection_info(svc, MagicMock(), 1024, MagicMock())

        svc.collection_registry.recreate_records_collections.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_failed_rebuild_refuses_the_change(self) -> None:
        """The rebuild drops the old collection first; reporting success after
        it fails would let the caller save or delete the model on top of that."""
        registry = make_collection_registry("records")
        registry.recreate_records_collections = AsyncMock(side_effect=RuntimeError("boom"))
        svc = _retrieval_service(
            registry=registry,
            info=VectorCollectionInfo(
                name="records", exists=True, dense_dimension=768, points_count=0
            ),
        )

        with pytest.raises(HTTPException) as exc:
            await check_collection_info(svc, MagicMock(), 1024, MagicMock())

        assert exc.value.status_code == 503
        assert "could not be rebuilt" in exc.value.detail["error"]
        assert exc.value.detail["details"]["error_code"] == "vector_store_rebuild_failed"
        assert exc.value.detail["details"]["reason"] == exc.value.detail["error"]


class TestEmptyManifestRebuild:
    @pytest.mark.asyncio
    async def test_nothing_managed_creates_nothing(self):
        """Creating one here would have to invent a context; under a per-org or
        per-connector strategy that names a collection belonging to nobody."""
        registry = make_collection_registry("records")
        registry.recreate_records_collections = AsyncMock(return_value=[])
        svc = _retrieval_service(registry=registry)

        await recreate_collection(svc, 1024, MagicMock())

        registry.ensure_collection.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_rebuild_records_the_new_model(self, monkeypatch) -> None:
        """The outgoing model left on a rebuilt collection refuses every search and write of the new one."""
        from app.api.routes import health

        registry = make_collection_registry("records")
        registry.recreate_records_collections = AsyncMock(return_value=["records"])
        await recreate_collection(_retrieval_service(registry=registry), 1024, MagicMock(), embedding_model="bge-m3")
        registry.recreate_records_collections.assert_awaited_once_with(1024, embedding_model="bge-m3")

        recreate = AsyncMock()
        monkeypatch.setattr(health, "recreate_collection", recreate)
        await health.handle_model_change(MagicMock(), "bge-large-en-v1.5", "BAAI/bge-m3", 1024, 0, 1024, MagicMock())
        assert recreate.await_args.kwargs["embedding_model"] == "bge-m3"

    @pytest.mark.asyncio
    async def test_rebuild_failure_propagates(self):
        registry = make_collection_registry("records")
        registry.recreate_records_collections = AsyncMock(side_effect=RuntimeError("boom"))
        svc = _retrieval_service(registry=registry)

        with pytest.raises(RuntimeError):
            await recreate_collection(svc, 1024, MagicMock())


def _managed(name: str, collection_type: str, dimension: int) -> ManagedCollection:
    return ManagedCollection(
        name=name,
        collection_type=collection_type,
        embedding_dimension=dimension,
        strategy_name="single",
    )


def _service_with(
    managed: list[ManagedCollection], infos: dict[str, VectorCollectionInfo]
) -> AsyncMock:
    registry = make_collection_registry("records")
    registry.list_managed_collections = AsyncMock(return_value=managed)
    svc = _retrieval_service(registry=registry)
    svc.vector_db_service.get_collection_info = AsyncMock(side_effect=lambda name: infos[name])
    return svc


class TestEntityIndexIsNotIndexedContent:
    """The entity index rebuild embeds graph nodes with the built-in model on a
    fresh org; counting those points refused the admin's first embedding model
    as if their content were already indexed."""

    @pytest.mark.asyncio
    async def test_entity_points_are_not_counted(self) -> None:
        svc = _service_with(
            [_managed("entities", "entities", 1024)],
            {"entities": VectorCollectionInfo(name="entities", exists=True, dense_dimension=1024, points_count=3)},
        )

        assert await survey_managed_collections(svc, MagicMock()) == (0, 0)
        svc.vector_db_service.get_collection_info.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_model_change_with_only_entity_points_is_allowed(self) -> None:
        svc = _service_with(
            [_managed("entities", "entities", 1024)],
            {"entities": VectorCollectionInfo(name="entities", exists=True, dense_dimension=1024, points_count=3)},
        )

        await check_collection_info(svc, MagicMock(), 1536, MagicMock())

        svc.collection_registry.recreate_records_collections.assert_not_awaited()
        # no records to rebuild, but the memory projection is of the outgoing model
        svc.collection_registry.drop_memory_collections.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_records_points_still_refuse_with_the_records_dimension(self) -> None:
        svc = _service_with(
            [_managed("entities", "entities", 1024), _managed("records", "records", 1536)],
            {
                "entities": VectorCollectionInfo(name="entities", exists=True, dense_dimension=1024, points_count=3),
                "records": VectorCollectionInfo(name="records", exists=True, dense_dimension=1536, points_count=5),
            },
        )

        assert await survey_managed_collections(svc, MagicMock()) == (1536, 5)
        with pytest.raises(HTTPException) as exc:
            await check_collection_info(svc, MagicMock(), 1536, MagicMock())
        assert exc.value.status_code == 400


class TestSurveyNeedsNoOrg:
    @pytest.mark.asyncio
    async def test_the_survey_counts_every_org_and_needs_no_bound_org(self) -> None:
        """The model guard must see all points, and it runs with no org bound; the
        count must not shrink to one org's, nor the call fail for want of one."""
        from app.core import org_context
        from app.services.vector_db.models import CollectionConfig, VectorPoint
        from tests.support.in_memory_vector_db import InMemoryVectorDBService

        db = InMemoryVectorDBService()
        await db.create_collection("records", CollectionConfig(embedding_size=3))
        await db.upsert_points("records", [
            VectorPoint(id=f"{o}-{i}", dense_vector=[1.0, 0.0, 0.0], payload={"metadata": {"orgId": o}})
            for o in ("a", "b") for i in range(2)
        ])
        svc = _retrieval_service()
        svc.vector_db_service = db

        with pytest.raises(org_context.MissingOrgContext):
            org_context.current_org_id()
        assert await survey_managed_collections(svc, MagicMock()) == (3, 4)


class TestOrgUnknownRefusal:
    @pytest.mark.asyncio
    async def test_a_per_org_vector_space_with_no_org_bound_refuses_with_a_reason_the_admin_can_read(self, monkeypatch) -> None:
        monkeypatch.setattr("app.api.routes.health._spaces_per_org", lambda _service: True)
        svc = _retrieval_service()

        with pytest.raises(HTTPException) as exc:
            await check_collection_info(svc, MagicMock(), 1024, MagicMock())

        assert exc.value.status_code == 503
        detail = exc.value.detail
        assert "organisation" in detail["error"]
        assert detail["details"] == {"error_code": "embedding_change_org_unknown", "reason": detail["error"]}
        svc.vector_db_service.get_collection_info.assert_not_awaited()

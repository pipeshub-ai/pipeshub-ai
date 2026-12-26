"""The indexing container gives the pipeline the stored-content cleanup: a release has no fallback that drops a mapping row alone."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.containers.utils.utils import ContainerUtils
from app.modules.indexing.stored_content_cleanup import StoredContentCleanup


@pytest.mark.asyncio
async def test_the_pipeline_releases_stored_content() -> None:
    registry = MagicMock()
    pipeline = await ContainerUtils().create_indexing_pipeline(
        logger=MagicMock(), config_service=MagicMock(), graph_provider=MagicMock(),
        vector_db_service=MagicMock(), collection_registry=registry, blob_storage=MagicMock(),
    )

    assert isinstance(pipeline.stored_content, StoredContentCleanup)


def test_the_container_wires_blob_storage_into_the_pipeline() -> None:
    source = (Path(__file__).resolve().parents[3] / "app/containers/indexing.py").read_text()
    block = source[source.index("indexing_pipeline = providers.Resource("):]
    block = block[: block.index(")\n")]

    assert "blob_storage=blob_storage" in block

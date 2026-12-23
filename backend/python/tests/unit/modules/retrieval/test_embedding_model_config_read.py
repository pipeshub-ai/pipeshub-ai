"""get_embedding_model_instance reads the AI-models config through the cache unless its caller needs the value just written."""
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.retrieval.retrieval_service import RetrievalService


@pytest.mark.asyncio
@pytest.mark.parametrize(("kwargs", "use_cache"), [({}, True), ({"use_cache": False}, False)])
async def test_the_config_read_honours_use_cache(kwargs: dict, use_cache: bool) -> None:
    service = RetrievalService.__new__(RetrievalService)
    service.logger = logging.getLogger("test")
    service.config_service = MagicMock(get_config=AsyncMock(side_effect=RuntimeError("stop after the read")))

    assert await service.get_embedding_model_instance(**kwargs) is None
    assert service.config_service.get_config.await_args.kwargs["use_cache"] is use_cache
    assert service.config_service.get_config.await_args.kwargs["max_age_seconds"] == 60      # a lost change notification

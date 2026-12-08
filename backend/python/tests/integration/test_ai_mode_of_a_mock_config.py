"""The integration suites read a mock configuration service's AI mode as cloud, as the unit tests do (conftest.py)."""

from unittest.mock import AsyncMock


async def test_a_mock_config_service_lets_a_cloud_model_through() -> None:
    from app.ai_mode.funnel import require_local_in_private_mode

    await require_local_in_private_mode(
        AsyncMock(), "embedding", "cohere", {"model": "embed-v4.0"}
    )

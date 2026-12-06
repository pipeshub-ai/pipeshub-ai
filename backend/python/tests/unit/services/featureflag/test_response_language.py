from __future__ import annotations

from typing import Any

import pytest

from app.services.featureflag.platform_settings import response_language


class _Config:
    def __init__(self, blob: dict[str, Any]) -> None:
        self.blob = blob

    async def get_config(self, *_args: object, **_kwargs: object) -> dict[str, Any]:
        return self.blob


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("blob", "expected"),
    [
        ({"responseLanguage": " Hindi "}, "Hindi"),
        ({"responseLanguage": ""}, None),
        ({"responseLanguage": 5}, None),
        ({}, None),
    ],
)
async def test_response_language_reads_the_labs_setting(blob: dict[str, Any], expected: str | None) -> None:
    assert await response_language(_Config(blob)) == expected


@pytest.mark.asyncio
async def test_response_language_is_none_without_a_config_service() -> None:
    assert await response_language(None) is None

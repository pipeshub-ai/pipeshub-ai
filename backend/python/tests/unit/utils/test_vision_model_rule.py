"""One rule picks the model that reads images, for scanned pages and for image descriptions alike.

The indexing role's model when it reads images; otherwise the default model when it reads
images; otherwise the first model that does. Scanned-PDF OCR already followed it; image
descriptions used the indexing role only, so with a text-only indexing model and a
multimodal model also configured, scans were read but pictures were silently left
without text.
"""

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.utils.llm import any_model_reads_images, pick_vision_model_config

TEXT = {"provider": "openAI", "modelKey": "t", "isDefault": True, "configuration": {"model": "text-only"}}
VISION = {"provider": "anthropic", "modelKey": "v", "isMultimodal": True, "configuration": {"model": "vision"}}
NESTED = {"provider": "gemini", "modelKey": "n", "configuration": {"model": "n", "isMultimodal": True}}


class TestPick:
    def test_none_when_no_model_reads_images(self) -> None:
        assert pick_vision_model_config([TEXT]) is None
        assert pick_vision_model_config(None) is None
        assert pick_vision_model_config("garbage") is None

    def test_default_wins_when_it_reads_images(self) -> None:
        default_vision = {**VISION, "modelKey": "dv", "isDefault": True}
        assert pick_vision_model_config([VISION, default_vision]) is default_vision

    def test_first_multimodal_when_default_cannot(self) -> None:
        assert pick_vision_model_config([TEXT, NESTED, VISION]) is NESTED


class TestAnyModelReadsImages:
    """The check the settings notice mirrors: the indexing model from any bucket, the fallback from ``llm`` only."""

    LEGACY = {**VISION, "modelKey": "m"}

    def test_a_vision_model_in_an_older_bucket_counts_only_as_the_indexing_model(self) -> None:
        settings: dict[str, Any] = {"llm": [TEXT], "multiModal": [self.LEGACY]}
        assert any_model_reads_images(settings) is False
        settings["modelRoles"] = {"indexing": {"modelType": "multiModal", "modelKey": "m"}}
        assert any_model_reads_images(settings) is True

    def test_the_llm_fallback_and_no_settings(self) -> None:
        assert any_model_reads_images({"llm": [TEXT, NESTED]}) is True
        assert any_model_reads_images({"llm": [TEXT], "modelRoles": {"indexing": {"modelType": "llm", "modelKey": "gone"}}}) is False
        assert any_model_reads_images(None) is False


def _config_service(llms: list[dict[str, Any]]) -> MagicMock:
    service = MagicMock()
    service.get_config = AsyncMock(return_value={"llm": llms})
    return service


async def test_image_describer_falls_back_to_a_multimodal_model() -> None:
    from app.modules.transformers.image_description import ImageDescriber

    text_llm, vision_llm = MagicMock(name="text"), MagicMock(name="vision")
    with (
        patch("app.utils.llm.get_llm_for_role", new=AsyncMock(return_value=(text_llm, TEXT))),
        patch("app.utils.llm.build_chat_model", new=AsyncMock(return_value=vision_llm)) as build,
    ):
        model = await ImageDescriber(logging.getLogger("t"), _config_service([TEXT, VISION]))._vision_model()
    assert model is vision_llm
    assert build.await_args.args[1] == "anthropic"


async def test_image_describer_none_when_no_model_reads_images() -> None:
    from app.modules.transformers.image_description import ImageDescriber

    with patch("app.utils.llm.get_llm_for_role", new=AsyncMock(return_value=(MagicMock(), TEXT))):
        assert await ImageDescriber(logging.getLogger("t"), _config_service([TEXT]))._vision_model() is None


async def test_vision_llm_outage_is_not_read_as_no_model() -> None:
    from app.exceptions.indexing_exceptions import AISettingsUnavailableError
    from app.utils.llm import get_vision_llm

    service = MagicMock()
    service.get_config = AsyncMock(side_effect=ConnectionError("store down"))
    with (
        patch("app.utils.llm.get_llm_for_role", new=AsyncMock(return_value=(MagicMock(), TEXT))),
        pytest.raises(AISettingsUnavailableError),
    ):
        await get_vision_llm(service)


async def test_an_unreadable_placement_rule_is_not_read_as_no_model() -> None:
    """With no model in the llm bucket that reads images, swallowing the indexing role's outage would answer None and
    the record would be stored without its image text instead of retried."""
    from app.utils.llm import LLMUnavailableError, get_vision_llm

    build = AsyncMock(side_effect=AssertionError("scanned past an outage"))
    with (
        patch("app.utils.llm.get_llm_for_role", new=AsyncMock(side_effect=LLMUnavailableError("policy unreadable"))),
        patch("app.utils.llm.build_chat_model", new=build),
        pytest.raises(LLMUnavailableError),
    ):
        await get_vision_llm(_config_service([TEXT]))
    build.assert_not_awaited()


def _picture_record() -> Any:  # noqa: ANN401
    from app.models.blocks import (
        Block,
        BlocksContainer,
        BlockType,
        DataFormat,
        ImageMetadata,
    )

    block = Block(
        index=0, type=BlockType.IMAGE, format=DataFormat.BASE64, data={"uri": "data:image/png;base64,AA"},
        image_metadata=ImageMetadata(image_size={"width": 800, "height": 600}),
    )
    return BlocksContainer(blocks=[block], block_groups=[])


async def test_a_fallback_reader_a_placement_rule_refuses_leaves_the_record_indexable() -> None:
    from app.modules.transformers.image_description import ImageDescriber
    from app.utils.llm import ModelNotAllowedError

    with (
        patch("app.utils.llm.get_llm_for_role", new=AsyncMock(return_value=(MagicMock(), TEXT))),
        patch("app.utils.llm.build_chat_model", new=AsyncMock(side_effect=ModelNotAllowedError("refused"))),
    ):
        written = await ImageDescriber(logging.getLogger("t"), _config_service([TEXT, VISION])).annotate(_picture_record())
    assert written == 0


async def test_descriptions_turned_off_resolve_no_model() -> None:
    from app.modules.transformers.image_description import (
        MAX_IMAGES_ENV_VAR,
        ImageDescriber,
    )

    service = MagicMock()
    service.get_config = AsyncMock(side_effect=ConnectionError("store down"))
    resolve = AsyncMock(side_effect=AssertionError("resolved a model"))
    with (
        patch.dict("os.environ", {MAX_IMAGES_ENV_VAR: "0"}),
        patch("app.utils.llm.get_llm_for_role", new=resolve),
    ):
        written = await ImageDescriber(logging.getLogger("t"), service).annotate(_picture_record())
    assert written == 0
    resolve.assert_not_awaited()

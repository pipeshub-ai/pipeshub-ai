"""`app/modules/transformers/image_description.py` — the vision pass that gives
every image block words.

The contract: prose lands on `image_metadata.description` before the record is
stored, without ever failing the record and without paying twice for an image
that has not changed.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.indexing_exceptions import AISettingsUnavailableError
from app.models.blocks import (
    Block,
    BlocksContainer,
    BlockType,
    DataFormat,
    ImageMetadata,
)
from app.modules.transformers.image_description import (
    MAX_IMAGES_ENV_VAR,
    ImageDescriber,
    harvest_descriptions,
)
from app.utils.llm import LLMUnavailableError
from tests.support.log_capture import failure_line
from tests.support.loop_clock import virtual_loop_time


def _png(width: int = 800, height: int = 600, seed: int = 0) -> str:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (seed * 11 % 256, 40, 90)).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def _image_block(index: int = 0, uri: str | None = None, description: str | None = None) -> Block:
    return Block(
        index=index,
        type=BlockType.IMAGE,
        format=DataFormat.BASE64,
        data={"uri": uri if uri is not None else _png(seed=index)},
        image_metadata=ImageMetadata(description=description) if description else None,
    )


def _container(*blocks: Block) -> BlocksContainer:
    return BlocksContainer(blocks=list(blocks), block_groups=[])


def _describer(response: str = "A bar chart of Q3 revenue", *, multimodal: bool = True) -> tuple:
    """Returns (describer, vlm_mock) with the model that reads images stubbed (none when not *multimodal*)."""
    vlm = MagicMock()
    vlm.ainvoke = AsyncMock(return_value=MagicMock(content=response))
    describer = ImageDescriber(logging.getLogger("test"), MagicMock())
    patcher = patch(
        "app.utils.llm.get_vision_llm",
        new=AsyncMock(return_value=(vlm, {"isMultimodal": True}) if multimodal else None),
    )
    return describer, vlm, patcher


class TestAnnotate:
    async def test_writes_a_description_onto_each_image_block(self) -> None:
        describer, vlm, patcher = _describer()
        container = _container(_image_block(0), _image_block(1))

        with patcher:
            written = await describer.annotate(container)

        assert written == 2
        assert all(b.image_metadata.description == "A bar chart of Q3 revenue" for b in container.blocks)
        assert vlm.ainvoke.await_count == 2

    async def test_blocks_that_already_have_prose_are_left_alone(self) -> None:
        """The record is written to blob twice (index, then enrichment); the
        second pass must be free."""
        describer, vlm, patcher = _describer()
        container = _container(_image_block(0, description="already described"))

        with patcher:
            written = await describer.annotate(container)

        assert written == 0
        assert vlm.ainvoke.await_count == 0
        assert container.blocks[0].image_metadata.description == "already described"

    async def test_page_furniture_is_not_described(self) -> None:
        """Most images in a report are logos and rules; paying a vision call
        for each is the cost this pass has to avoid."""
        describer, vlm, patcher = _describer()
        container = _container(
            _image_block(0, uri=_png(32, 32)),        # icon
            _image_block(1, uri=_png(1200, 40)),      # divider
            _image_block(2, uri=_png(900, 700)),      # a real figure
        )

        with patcher:
            written = await describer.annotate(container)

        assert written == 1
        assert vlm.ainvoke.await_count == 1
        assert container.blocks[0].image_metadata is None
        assert container.blocks[2].image_metadata.description

    async def test_a_text_only_indexing_model_describes_nothing(self) -> None:
        describer, vlm, patcher = _describer(multimodal=False)
        container = _container(_image_block(0))

        with patcher:
            written = await describer.annotate(container)

        assert written == 0
        assert vlm.ainvoke.await_count == 0

    async def test_one_failed_image_does_not_lose_the_others(self) -> None:
        describer, vlm, patcher = _describer()
        vlm.ainvoke = AsyncMock(side_effect=[RuntimeError("vision down"), MagicMock(content="ok")])
        container = _container(_image_block(0), _image_block(1))

        with patcher:
            written = await describer.annotate(container)

        assert written == 1

    async def test_a_broken_model_never_fails_the_record(self) -> None:
        """An undescribed record is still worth indexing."""
        describer = ImageDescriber(logging.getLogger("test"), MagicMock())
        container = _container(_image_block(0))

        with patch(
            "app.utils.llm.get_vision_llm",
            new=AsyncMock(side_effect=RuntimeError("no model configured")),
        ):
            assert await describer.annotate(container) == 0

    async def test_unreadable_ai_settings_fail_the_record_for_a_retry(self) -> None:
        """An outage is not "no model reads images": the record must not be stored without its image text."""
        describer = ImageDescriber(logging.getLogger("test"), MagicMock())
        container = _container(_image_block(0))

        with patch(
            "app.utils.llm.get_vision_llm",
            new=AsyncMock(side_effect=AISettingsUnavailableError("settings store down")),
        ), pytest.raises(AISettingsUnavailableError):
            await describer.annotate(container)

        assert container.blocks[0].image_metadata is None

    async def test_a_model_provider_outage_fails_the_record_for_a_retry(self) -> None:
        """A provider that cannot be reached is an outage too, not "no model reads images"."""
        describer = ImageDescriber(logging.getLogger("test"), MagicMock())
        container = _container(_image_block(0))

        with patch(
            "app.utils.llm.get_vision_llm", new=AsyncMock(side_effect=LLMUnavailableError("provider down")),
        ), pytest.raises(LLMUnavailableError):
            await describer.annotate(container)

        assert container.blocks[0].image_metadata is None

    async def test_a_model_that_cannot_be_built_is_logged_once_without_its_text(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        describer = ImageDescriber(logging.getLogger("test.describer"), MagicMock())
        with patch(
            "app.utils.llm.get_vision_llm", new=AsyncMock(side_effect=RuntimeError("key sk-secret-123 rejected")),
        ), caplog.at_level(logging.DEBUG, logger="test.describer"):
            assert await describer.annotate(_container(_image_block(0))) == 0

        failure_line(caplog.records, "image_describer.vision_model_unresolved", "internal", logging.WARNING,
                     "sk-secret-123")

    async def test_unreadable_ai_settings_reach_the_describer_from_the_settings_read(self) -> None:
        """The same outage raised where it starts, the settings read under the vision-model rule."""
        describer = ImageDescriber(logging.getLogger("test"), MagicMock())
        container = _container(_image_block(0))

        with patch(
            "app.utils.llm.get_llm_for_role",
            new=AsyncMock(side_effect=AISettingsUnavailableError("settings store down")),
        ), pytest.raises(AISettingsUnavailableError):
            await describer.annotate(container)

    async def test_an_open_circuit_makes_the_record_wait_instead_of_completing_without_words(self) -> None:
        """Nothing was sent: the provider is out, not the image at fault. Indexed now, the image's words could not be found."""
        from app.services.llm_gateway.gateway import ProviderUnavailableError
        from app.utils.llm import LLMUnavailableError

        describer, _vlm, patcher = _describer()
        refusal = ProviderUnavailableError("circuit open", provider="p", retry_after=12.0, sent=False)
        container = _container(_image_block(0), _image_block(1))

        with patcher, patch.object(describer, "_describe_one", new=AsyncMock(side_effect=refusal)):
            with pytest.raises(LLMUnavailableError) as raised:
                await describer.annotate(container)

        assert raised.value is refusal
        assert raised.value.retry_after == 12.0
        assert all(b.image_metadata is None or not b.image_metadata.description for b in container.blocks)

    async def test_a_rate_limit_that_names_a_wait_makes_the_record_wait(self) -> None:
        from app.services.llm_gateway.gateway import RateLimited
        from app.utils.llm import LLMUnavailableError

        describer, _vlm, patcher = _describer()
        limited = RateLimited("slow down", provider="p", retry_after=90.0)
        with patcher, patch.object(describer, "_describe_one", new=AsyncMock(side_effect=limited)):
            with pytest.raises(LLMUnavailableError):
                await describer.annotate(_container(_image_block(0)))

    async def test_a_sent_call_that_failed_is_skipped_as_before(self) -> None:
        """A call that reached the provider and failed may be about this image: the others are still described."""
        from app.services.llm_gateway.gateway import ProviderUnavailableError

        describer, _vlm, patcher = _describer()
        failed = ProviderUnavailableError("timed out", provider="p", sent=True)
        container = _container(_image_block(0), _image_block(1))

        with patcher, patch.object(describer, "_describe_one", new=AsyncMock(side_effect=[failed, "ok"])):
            assert await describer.annotate(container) == 1

    async def test_after_a_refusal_no_further_images_are_sent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.transformers import image_description
        from app.services.llm_gateway.gateway import ProviderUnavailableError
        from app.utils.llm import LLMUnavailableError

        monkeypatch.setattr(image_description, "_CONCURRENCY", 1)
        describer, _vlm, patcher = _describer()
        refusal = ProviderUnavailableError("circuit open", provider="p", sent=False)
        describe_one = AsyncMock(side_effect=refusal)
        container = _container(*(_image_block(i) for i in range(4)))

        with patcher, patch.object(describer, "_describe_one", new=describe_one):
            with pytest.raises(LLMUnavailableError):
                await describer.annotate(container)

        assert describe_one.await_count == 1

    async def test_records_without_images_do_no_work(self) -> None:
        describer, vlm, patcher = _describer()
        text_block = Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="hello")

        with patcher:
            assert await describer.annotate(_container(text_block)) == 0
        assert vlm.ainvoke.await_count == 0

    async def test_empty_container_is_not_an_error(self) -> None:
        describer, _vlm, patcher = _describer()
        with patcher:
            assert await describer.annotate(None) == 0
            assert await describer.annotate(_container()) == 0

    async def test_an_empty_response_is_not_written(self) -> None:
        describer, _vlm, patcher = _describer(response="   ")
        container = _container(_image_block(0))

        with patcher:
            assert await describer.annotate(container) == 0
        assert container.blocks[0].image_metadata is None


class TestPerRecordCap:
    async def test_the_cap_bounds_a_pathological_record(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(MAX_IMAGES_ENV_VAR, "3")
        describer, vlm, patcher = _describer()
        container = _container(*(_image_block(i) for i in range(10)))

        with patcher:
            written = await describer.annotate(container)

        assert written == 3
        assert vlm.ainvoke.await_count == 3

    async def test_a_zero_cap_disables_the_pass(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(MAX_IMAGES_ENV_VAR, "0")
        describer, vlm, patcher = _describer()

        with patcher:
            assert await describer.annotate(_container(_image_block(0))) == 0
        assert vlm.ainvoke.await_count == 0


class TestBudget:
    async def test_a_stalled_call_is_skipped_when_the_budget_runs_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """One stalled vision call held a chat upload for six minutes, long past
        the browser's 90s wait (PP-256). The caller's budget bounds the pass."""
        virtual_loop_time(monkeypatch)
        loop = asyncio.get_running_loop()
        describer, vlm, patcher = _describer()
        container = _container(_image_block(0), _image_block(1), _image_block(2))
        stalled_uri = container.blocks[1].data["uri"]

        async def respond(messages: list, **_invoke_kwargs: object) -> MagicMock:
            if messages[0].content[1]["image_url"]["url"] == stalled_uri:
                await asyncio.sleep(30)
            return MagicMock(content="A bar chart of Q3 revenue")

        vlm.ainvoke = AsyncMock(side_effect=respond)
        started = loop.time()
        with patcher:
            written = await describer.annotate(container, budget_s=0.5)

        # The pass ends at the budget, not when the stalled call would have answered (30 s).
        assert loop.time() - started == pytest.approx(0.5)
        assert written == 2
        assert container.blocks[1].image_metadata is None
        assert container.blocks[0].image_metadata.description == "A bar chart of Q3 revenue"


class TestInheritance:
    async def test_unchanged_images_reuse_the_previous_versions_prose(self) -> None:
        """Connector re-syncs re-parse documents that have not changed. Paying
        again for those descriptions is the largest avoidable cost here."""
        uri = _png(seed=7)
        previous = {
            "block_containers": {
                "blocks": [{
                    "type": BlockType.IMAGE.value,
                    "data": {"uri": uri},
                    "image_metadata": {"description": "carried forward"},
                }],
            },
        }
        describer, vlm, patcher = _describer()
        container = _container(_image_block(0, uri=uri))

        with patcher:
            written = await describer.annotate(container, inherited=harvest_descriptions(previous))

        assert written == 1
        assert vlm.ainvoke.await_count == 0, "no vision call for an unchanged image"
        assert container.blocks[0].image_metadata.description == "carried forward"

    async def test_changed_images_are_described_afresh(self) -> None:
        previous = {
            "block_containers": {
                "blocks": [{
                    "type": BlockType.IMAGE.value,
                    "data": {"uri": _png(seed=1)},
                    "image_metadata": {"description": "the old figure"},
                }],
            },
        }
        describer, vlm, patcher = _describer()
        container = _container(_image_block(0, uri=_png(seed=2)))

        with patcher:
            await describer.annotate(container, inherited=harvest_descriptions(previous))

        assert vlm.ainvoke.await_count == 1
        assert container.blocks[0].image_metadata.description == "A bar chart of Q3 revenue"

    @pytest.mark.parametrize(
        "record",
        [None, {}, {"block_containers": None}, {"block_containers": {"blocks": ["junk"]}}],
    )
    def test_harvest_tolerates_whatever_storage_returns(self, record) -> None:
        assert harvest_descriptions(record) == {}

    def test_harvest_ignores_blocks_with_no_description(self) -> None:
        record = {
            "block_containers": {
                "blocks": [
                    {"type": BlockType.IMAGE.value, "data": {"uri": "u1"}},
                    {"type": BlockType.IMAGE.value, "data": {"uri": "u2"},
                     "image_metadata": {"description": "  "}},
                    {"type": BlockType.TEXT.value, "data": "text"},
                ],
            },
        }
        assert harvest_descriptions(record) == {}

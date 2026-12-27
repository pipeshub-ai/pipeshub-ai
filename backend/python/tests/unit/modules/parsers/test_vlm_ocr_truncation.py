"""A VLM OCR page cut off at the output cap keeps its text, and the result names it.

Before, a cut-off page was sent twice with the same image, prompt and cap, then indexed as ``""``: its text was lost from
search and nothing said so. Now a cut-off page is read another way, in this order: one resend at a larger cap (OpenAI-compatible
endpoints only, and only when the cut-off answer is not a loop), the page in two halves, the page's text layer, and the cut-off
answer trimmed of its incomplete end. A page not read whole is listed in ``unreadable_pages``.
"""

from __future__ import annotations

import base64
import logging
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import numpy as np
import openai
import pytest
from PIL import Image

from app.modules.parsers.pdf.ocr_handler import OCRStrategy
from app.modules.parsers.pdf.vlm_ocr_strategy import (
    VLMOCRStrategy,
    VlmOutputTruncated,
    _split_page_image,
    _tail_repeats,
    _trim_partial,
)
from app.services.llm_gateway.gateway import LLMGateway


def _png(width: int, rows: list[int]) -> str:
    """A grayscale page image, one value per pixel row."""
    pixels = np.array([[value] * width for value in rows], dtype=np.uint8)
    buf = BytesIO()
    Image.fromarray(pixels, mode="L").save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


# Page 1: ink in rows 0-29, a blank band in rows 30-49, light ink below. The split cuts at row 30: halves of 30 and 50 rows.
PAGE_1 = _png(40, [10] * 30 + [255] * 20 + [100] * 30)
PAGE_2 = _png(30, [255] * 80)

DENSE = "row one\nrow two\nrow thr"          # cut mid-line
LOOP = "head\n" + "| a | b |\n" * 60 + "| a"  # a model repeating one table row until the cap


def _kind(messages: Any) -> str:  # noqa: ANN401
    url = messages[0].content[1]["image_url"]["url"]
    with Image.open(BytesIO(base64.b64decode(url.split(",", 1)[1]))) as img:
        width, height = img.size
    if width == 30:
        return "page2" if height == 80 else "page2-half"
    return {80: "full", 30: "top", 50: "bottom"}[height]


class _Model:
    """A vision model scripted per image kind (the full page 1, its top or bottom half, page 2). A step is
    ``(finish, content)`` (finish: a reason string or a response_metadata dict) or an exception to raise; an
    unscripted call answers ``"<kind> text"`` cleanly. Records each call's kind and ``max_tokens``."""

    model_name = "vlm-test"

    def __init__(self, **scripts: list[Any]) -> None:
        self.scripts = {kind: list(steps) for kind, steps in scripts.items()}
        self.calls: list[tuple[str, Any]] = []

    async def ainvoke(self, messages: Any, **kw: Any) -> Any:  # noqa: ANN401
        kind = _kind(messages)
        self.calls.append((kind, kw.get("max_tokens")))
        script = self.scripts.get(kind)
        step = script.pop(0) if script else ("stop", f"{kind} text")
        if isinstance(step, BaseException):
            raise step
        finish, content, *usage = step
        metadata = finish if isinstance(finish, dict) else {"finish_reason": finish}
        return SimpleNamespace(content=content, response_metadata=metadata, usage_metadata=usage[0] if usage else None)

    def count(self, kind: str) -> int:
        return sum(1 for k, _ in self.calls if k == kind)

    def caps(self, kind: str) -> list[Any]:
        return [cap for k, cap in self.calls if k == kind]


def _strategy(model: _Model, llm_config: dict[str, Any] | None = None) -> VLMOCRStrategy:
    strategy = VLMOCRStrategy(logging.getLogger("t"), MagicMock())
    strategy.llm = model  # type: ignore[assignment]
    strategy.llm_config = llm_config
    strategy.doc = MagicMock()
    strategy.doc.pages = [MagicMock(page_number=1, width=10, height=20), MagicMock(page_number=2, width=10, height=20)]
    for page in strategy.doc.pages:
        page.extract_text.return_value = ""
    strategy._page_images = {1: PAGE_1, 2: PAGE_2}
    return strategy


def _compatible(**configuration: object) -> dict[str, Any]:
    return {"provider": "openAICompatible", "configuration": {"model": "some-vl", **configuration}}


async def _run(strategy: VLMOCRStrategy) -> dict[str, Any]:
    gateway = LLMGateway(2)
    with patch.object(strategy, "_preload_page_images", new_callable=AsyncMock), \
            patch("app.modules.parsers.pdf.vlm_ocr_strategy.get_llm_gateway", return_value=gateway):
        return await strategy._preprocess_document()


# ---- the ladder ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "cut",
    [{"finish_reason": "length"}, {"stop_reason": "max_tokens"}, {"finish_reason": "MAX_TOKENS"},
     {"stopReason": "max_tokens"}, {"done_reason": "length"}],
    ids=["openai", "anthropic", "gemini", "bedrock", "ollama"],
)
async def test_a_page_cut_off_every_time_keeps_its_text_and_is_listed(cut: dict[str, Any]) -> None:
    model = _Model(
        full=[(cut, DENSE)] * 4,
        top=[(cut, "top one\ntop two\ntop th")],
        bottom=[(cut, "bottom one\nbottom tw")],
    )
    result = await _run(_strategy(model))
    # Not OpenAI-compatible: no resend at the same cap, straight to the halves.
    assert (model.count("full"), model.count("top"), model.count("bottom")) == (1, 1, 1)
    assert model.count("page2") == 1
    assert result["pages"][0]["markdown"] == "top one\ntop two\n\nbottom one"
    assert result["unreadable_pages"] == [1]


async def test_a_page_cut_off_once_is_read_whole_in_halves() -> None:
    model = _Model(full=[("length", DENSE)])
    result = await _run(_strategy(model))
    assert result["pages"][0]["markdown"] == "top text\n\nbottom text"
    assert result["unreadable_pages"] == []
    assert model.count("full") == 1


async def test_an_openai_compatible_page_is_resent_once_at_the_larger_cap() -> None:
    model = _Model(full=[("length", DENSE), ("stop", "the whole page")])
    result = await _run(_strategy(model, _compatible()))
    assert model.caps("full") == [4096, 16384]
    assert model.count("top") == model.count("bottom") == 0
    assert result["pages"][0]["markdown"] == "the whole page"
    assert result["unreadable_pages"] == []


async def test_an_openai_compatible_page_cut_off_at_the_larger_cap_is_read_in_halves() -> None:
    model = _Model(full=[("length", DENSE), ("length", DENSE)])
    result = await _run(_strategy(model, _compatible()))
    assert model.caps("full") == [4096, 16384]
    assert model.caps("top") == model.caps("bottom") == [4096]
    assert result["pages"][0]["markdown"] == "top text\n\nbottom text"
    assert result["unreadable_pages"] == []


async def test_a_looping_answer_skips_the_larger_resend() -> None:
    """A loop fills any cap: a 16k resend of it would only take four times as long, and risk the client timeout."""
    model = _Model(full=[("length", LOOP)])
    result = await _run(_strategy(model, _compatible()))
    assert model.caps("full") == [4096]
    assert result["pages"][0]["markdown"] == "top text\n\nbottom text"


@pytest.mark.parametrize(
    ("config", "caps"),
    [
        (_compatible(contextLength=16384), [4096, 8192]),
        ({**_compatible(), "contextLength": "16384"}, [4096, 8192]),
        (_compatible(contextLength=12000), [4096]),  # 12000 - 8192 is below the base cap: no resend
        (_compatible(contextLength="not a number"), [4096, 16384]),
    ],
    ids=["16k-context", "top-level-field", "small-context", "unusable"],
)
async def test_the_resend_cap_leaves_room_for_the_input(config: dict[str, Any], caps: list[int]) -> None:
    model = _Model(full=[("length", DENSE), ("stop", "the whole page")])
    await _run(_strategy(model, config))
    assert model.caps("full") == caps


async def test_a_refused_resend_falls_through_to_the_halves() -> None:
    request = httpx.Request("POST", "http://vlm.invalid/v1/chat/completions")
    refusal = openai.BadRequestError("too long", response=httpx.Response(400, request=request), body=None)
    model = _Model(full=[("length", DENSE), refusal])
    result = await _run(_strategy(model, _compatible()))
    assert model.caps("full") == [4096, 16384]
    assert result["pages"][0]["markdown"] == "top text\n\nbottom text"
    assert result["unreadable_pages"] == []


async def test_the_text_layer_is_used_when_no_send_reads_the_page() -> None:
    model = _Model(full=[("length", LOOP)], top=[("length", LOOP)], bottom=[("length", LOOP)])
    strategy = _strategy(model)
    layer = "plain text layer words " * 10
    strategy.doc.pages[0].extract_text.return_value = layer
    with patch.object(OCRStrategy, "has_unreadable_text", return_value=False):
        result = await _run(strategy)
    assert result["pages"][0]["markdown"] == layer.strip()
    assert result["unreadable_pages"] == [1]


@pytest.mark.parametrize("layer_longer", [True, False])
async def test_a_half_read_page_keeps_the_longer_of_its_halves_and_its_text_layer(layer_longer: bool) -> None:
    """One half spends its whole cap without a visible line; the other is read. The page's text layer holds the whole page."""
    bottom = "bottom line\n" * (40 if not layer_longer else 2)
    model = _Model(full=[("length", DENSE)], top=[("length", "")], bottom=[("stop", bottom)])
    strategy = _strategy(model)
    layer = "whole page text layer " * 20
    strategy.doc.pages[0].extract_text.return_value = layer
    with patch.object(OCRStrategy, "has_unreadable_text", return_value=False):
        result = await _run(strategy)
    assert result["pages"][0]["markdown"] == (layer.strip() if layer_longer else bottom.strip())
    assert result["unreadable_pages"] == [1]


async def test_an_unreadable_or_short_text_layer_is_not_used() -> None:
    model = _Model(full=[("length", LOOP)], top=[("length", LOOP)], bottom=[("length", LOOP)])
    strategy = _strategy(model)
    strategy.doc.pages[0].extract_text.return_value = "(cid:1)(cid:2) " * 20
    with patch.object(OCRStrategy, "has_unreadable_text", return_value=True):
        result = await _run(strategy)
    assert result["pages"][0]["markdown"] == ""
    strategy.doc.pages[0].extract_text.return_value = "too short"
    model = _Model(full=[("length", LOOP)], top=[("length", LOOP)], bottom=[("length", LOOP)])
    strategy.llm = model  # type: ignore[assignment]
    strategy._page_images = {1: PAGE_1, 2: PAGE_2}
    with patch.object(OCRStrategy, "has_unreadable_text", return_value=False):
        result = await _run(strategy)
    assert result["pages"][0]["markdown"] == ""


async def test_loop_output_is_never_indexed() -> None:
    model = _Model(full=[("length", LOOP)], top=[("length", LOOP)], bottom=[("length", LOOP)])
    result = await _run(_strategy(model))
    assert result["pages"][0]["markdown"] == ""
    assert result["unreadable_pages"] == [1]


async def test_a_document_whose_every_page_is_cut_off_completes_with_their_partial_text() -> None:
    model = _Model(
        full=[("length", DENSE)], top=[("length", DENSE)], bottom=[("length", DENSE)],
        page2=[("length", "second one\nsecond tw")], **{"page2-half": [("length", "half one\nhalf tw")] * 2},
    )
    result = await _run(_strategy(model))
    assert result["unreadable_pages"] == [1, 2]
    assert all(page["markdown"] for page in result["pages"])


async def test_a_document_whose_every_page_yields_nothing_still_fails() -> None:
    model = _Model(
        full=[("length", LOOP)], top=[("length", LOOP)], bottom=[("length", LOOP)],
        page2=[("length", LOOP)], **{"page2-half": [("length", LOOP)] * 2},
    )
    with pytest.raises(VlmOutputTruncated):
        await _run(_strategy(model))


async def test_a_cut_off_page_is_not_given_the_full_retry_allowance_again() -> None:
    """The ladder ends the page: a cut-off page whose halves fail another way is not sent three more times."""
    model = _Model(full=[("length", DENSE)], top=[ValueError("unreadable")], bottom=[ValueError("unreadable")])
    result = await _run(_strategy(model))
    assert (model.count("full"), model.count("top"), model.count("bottom")) == (1, 1, 1)
    assert result["pages"][0]["markdown"] == "row one\nrow two"
    assert result["unreadable_pages"] == [1]


async def test_a_partial_page_is_never_cached() -> None:
    model = _Model(full=[("length", DENSE)], top=[("length", DENSE)], bottom=[("length", DENSE)])
    strategy = _strategy(model)
    stored: list[Any] = []

    class _Cache:
        async def get_or_compute(self, key: Any, compute: Any) -> Any:  # noqa: ANN401
            value = await compute()
            if not hasattr(value, "value"):  # NotCached carries .value
                stored.append(value)
                return value
            return value.value

    with patch("app.modules.parsers.pdf.vlm_ocr_strategy.paid_cache_for", return_value=_Cache()), \
            patch("app.modules.parsers.pdf.vlm_ocr_strategy.cache_key", return_value="key"):
        result = await _run(strategy)
    assert result["unreadable_pages"] == [1]
    assert stored == ["page2 text"]


@pytest.mark.parametrize(
    ("usage", "fields"),
    [
        ({"input_tokens": 900, "output_tokens": 4096, "total_tokens": 4996, "output_token_details": {"reasoning": 4096}},
         {"output_tokens": 4096, "reasoning_tokens": 4096}),
        ({"input_tokens": 900, "output_tokens": 4096, "total_tokens": 4996}, {"output_tokens": 4096}),
        (None, {}),
    ],
    ids=["reasoning", "no-reasoning-count", "no-usage"],
)
async def test_the_truncation_line_counts_the_output_and_reasoning_tokens(
    usage: Any, fields: dict[str, int], caplog: pytest.LogCaptureFixture,  # noqa: ANN401
) -> None:
    model = _Model(full=[("length", "", usage)])
    with caplog.at_level(logging.WARNING):
        await _run(_strategy(model))
    [line] = [r for r in caplog.records if r.getMessage() == "vlm_ocr.page_truncated"]
    for name in ("output_tokens", "reasoning_tokens"):
        assert getattr(line, name, None) == fields.get(name)


async def test_an_empty_answer_to_the_larger_resend_is_not_a_read_page() -> None:
    """The first send ran into the cap, so the page has text: an empty "complete" answer is a failed read, not a blank page."""
    model = _Model(full=[("length", DENSE), ("stop", "")])
    result = await _run(_strategy(model, _compatible()))
    assert model.caps("full") == [4096, 16384]
    assert result["pages"][0]["markdown"] == "top text\n\nbottom text"
    assert result["unreadable_pages"] == []


async def test_two_empty_halves_are_not_a_read_page() -> None:
    model = _Model(full=[("length", DENSE)], top=[("stop", "")], bottom=[("stop", "")])
    result = await _run(_strategy(model))
    assert result["pages"][0]["markdown"] == "row one\nrow two"
    assert result["unreadable_pages"] == [1]


async def test_one_blank_half_is_fine_when_the_other_has_text() -> None:
    model = _Model(full=[("length", DENSE)], top=[("stop", "")])
    result = await _run(_strategy(model))
    assert result["pages"][0]["markdown"] == "bottom text"
    assert result["unreadable_pages"] == []


# ---- unchanged rules ---------------------------------------------------------------------------------------------

async def test_other_page_failures_keep_their_three_attempts() -> None:
    """Only a truncation takes the ladder: a page that failed some other way still gets the allowance it had."""
    strategy = _strategy(_Model())
    calls = 0

    async def failing(page: object, page_number: int | None = None) -> dict[str, Any]:
        nonlocal calls
        if page_number == 2:
            return {"page_number": 2, "markdown": "clean page", "width": 10, "height": 20}
        calls += 1
        raise ValueError("unreadable")

    with patch.object(strategy, "_preload_page_images", new_callable=AsyncMock), \
            patch.object(strategy, "process_page", side_effect=failing):
        result = await strategy._preprocess_document()
    assert calls == strategy.MAX_RETRY_ATTEMPTS + 1
    assert result["unreadable_pages"] == [1]


async def test_the_truncation_is_its_own_error_type_and_carries_the_cleaned_partial() -> None:
    model = _Model(full=[("length", "```markdown\nsome text\nmore")])
    strategy = _strategy(model)
    with patch("app.modules.parsers.pdf.vlm_ocr_strategy.get_llm_gateway", return_value=LLMGateway(1)), \
            pytest.raises(VlmOutputTruncated, match="page 1") as raised:
        await strategy._call_llm_for_markdown(PAGE_1, 1)
    assert raised.value.partial == "some text\nmore"


# ---- the helpers -------------------------------------------------------------------------------------------------

def test_trim_drops_the_cut_line_and_an_unfinished_table_row() -> None:
    assert _trim_partial(DENSE) == "row one\nrow two"
    assert _trim_partial("| x | y |\n|---|---|\n| 1 | 2 |\n| 3 | 4") == "| x | y |\n|---|---|\n| 1 | 2 |"
    assert _trim_partial("one line cut") == ""


def test_trim_collapses_a_repeating_tail_and_drops_output_that_is_mostly_loop() -> None:
    text = "intro\n" + "real line\n" * 2 + "a\nb\n" * 3 + "a"
    assert _trim_partial(text) == "intro\nreal line\nreal line\na\nb"
    assert _trim_partial(LOOP) == ""


def test_trim_drops_a_loop_within_one_line() -> None:
    """A loop of tokens with no line break is one long line: it is dropped like a repeating tail, and then the output is
    mostly loop, so none of it is kept."""
    assert _trim_partial("heading\n" + " ab" * 2000 + "\ncut") == ""
    long_line = " ".join(f"word{i}" for i in range(80))
    assert _trim_partial(f"{long_line}\nmore\ncut") == f"{long_line.strip()}\nmore"


def test_tail_repeats_tells_a_loop_from_dense_text() -> None:
    assert _tail_repeats(LOOP)
    assert _tail_repeats("x" + " ab" * 2000)
    assert not _tail_repeats(DENSE)
    assert not _tail_repeats("\n".join(f"| {i} | item {i} | {i * 7} |" for i in range(200)))


def test_the_split_cuts_at_the_least_ink_row_in_the_middle() -> None:
    top, bottom = _split_page_image(PAGE_1)
    sizes = []
    for half in (top, bottom):
        with Image.open(BytesIO(base64.b64decode(half.split(",", 1)[1]))) as img:
            sizes.append(img.size)
    assert sizes == [(40, 30), (40, 50)]

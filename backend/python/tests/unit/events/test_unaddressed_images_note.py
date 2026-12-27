"""A record whose images were left out because their web address is not given says so, on both indexing paths."""
from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.parsers.html_parser.selectolax_html_parser import SelectolaxHtmlParser
from app.modules.parsers.image_parser.image_parser import ImageParser
from app.modules.parsers.markdown.image_references import extract_and_replace_images
from app.modules.parsers.markdown.markdown_it_parser import MarkdownItParser
from app.modules.parsers.unaddressed_images import (
    lacks_web_address,
    unaddressed_images_note,
)
from app.services.parsing.text_fallback import (
    INDEXING_NOTE_KEY,
    is_clearable_parse_note,
)
from app.utils.user_errors import images_without_address_note
from tests.unit.events.test_processor import (
    _base_record_dict,
    _collect,
    _make_processor,
)

NOTE = images_without_address_note()
PIXEL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="

MARKDOWN = [
    ("# Plan\n\n![diagram](images/a.png)\n\nText.", True),
    ("# Plan\n\n![diagram][d]\n\nText.\n\n[d]: images/a.png\n", True),
    ('# Plan\n\n<p align="center"><img src="images/a.png"></p>\n\nText.', True),
    ("# Plan\n\nOnly text.", False),
    (f"# Plan\n\n![dot]({PIXEL})\n\nText.", False),
    # Not images: a sample in a code block or a code span, and a reference with no definition.
    ("# Plan\n\n```md\n![diagram](images/a.png)\n```\n\nText.", False),
    ('# Plan\n\n```html\n<img src="images/a.png">\n```\n\nText.', False),
    ("# Plan\n\nWrite `![diagram](images/a.png)` to add one.", False),
    ("# Plan\n\nSee ![this][that] later.", False),
    ("# Plan\n\n| How | Note |\n|---|---|\n| `![diagram](images/a.png)` | a sample |\n", False),
    ("# Plan\n\n- `![diagram](images/a.png)`\n", False),
    # Real ones a list or a table holds, by reference too.
    ("# Plan\n\n- ![diagram][d]\n\n[d]: images/a.png\n", True),
    ("# Plan\n\n| How |\n|---|\n| ![diagram](images/a.png) |\n", True),
    # A sample does not hide a real image beside it.
    ("# Plan\n\n`![diagram](images/a.png)`\n\n![diagram](images/a.png)", True),
    # Neither an unclosed tag before it nor a "<" or ">" in a value hides a real image.
    ('# Plan\n\n<div>\n<img \n<img title="a < b > c" src="images/a.png">\n</div>\n\nText.', True),
]
HTML = [
    ('<html><body><p>Text.</p><img src="images/a.png"></body></html>', True),
    ("<html><body><p>Text.</p></body></html>", False),
]


@pytest.mark.parametrize(("url", "missing"), [
    ("images/a.png", True), ("/a.png", True), ("//host.test/a.png", True), ("cid:part1", True), ("file:///a.png", True),
    ("https://host.test/a.png", False), (" HTTPS://host.test/a.png", False), ("http://host.test/a.png", False),
    (PIXEL, False), ("", False), ("[unknown reference: r]", False),
])
def test_which_references_lack_a_web_address(url: str, missing: bool) -> None:
    assert lacks_web_address(url) is missing


def test_an_image_with_an_address_that_could_not_be_fetched_is_not_noted() -> None:
    images = [{"url": "https://host.test/a.png", "new_alt_text": "Image_1"}]
    assert unaddressed_images_note(images, [None]) is None


def test_unclosed_image_tags_do_not_make_the_note_slow() -> None:
    def cost(word: str) -> float:
        markdown, images = extract_and_replace_images("![diagram](images/a.png)\n\n<div>\n" + word * 12_000)
        started = time.thread_time()  # this thread's CPU time, which a busy host does not add to
        assert unaddressed_images_note(images, [None], markdown) == NOTE
        return time.thread_time() - started

    cost("<imx ")  # the first call also imports the Markdown parser
    control = min(cost("<imx ") for _ in range(3))
    # Reading the rest of the text again from each tag would take hundreds of times as long.
    assert min(cost("<img ") for _ in range(3)) < 20 * control


def test_a_later_parse_may_clear_the_note() -> None:
    assert is_clearable_parse_note(NOTE)


# ---- in-process path -----------------------------------------------------------------------------------------------

async def _in_process(kind: str, content: str, **kwargs: object) -> tuple[list[str], set[str]]:
    proc, logger, graph, _ = _make_processor()
    graph.get_document.return_value = _base_record_dict()
    graph.update_node = AsyncMock(return_value=True)
    proc.parsers = {"md": MarkdownItParser(), "html": SelectolaxHtmlParser(), "png": ImageParser(logger)}
    if kind == "md":
        run = proc.process_md_document("a.md", "rec-1", content.encode(), "vr-1")
    else:
        run = proc.process_html_document("a.html", "rec-1", 1, "upload", "org-1", content.encode(), "vr-1", **kwargs)
    with patch("app.events.processor.IndexingPipeline") as pipeline:
        pipeline.return_value = MagicMock(apply=AsyncMock())
        events = await _collect(run)
    assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
    notes = [c.args[2]["indexingNote"] for c in graph.update_node.await_args_list if "indexingNote" in c.args[2]]
    return notes, proc.fallback_noted


@pytest.mark.parametrize(("kind", "content", "noted"), [("md", *c) for c in MARKDOWN] + [("html", *c) for c in HTML])
async def test_the_in_process_path_notes_the_record(kind: str, content: str, noted: bool) -> None:
    notes, fresh = await _in_process(kind, content)
    assert notes == ([NOTE] if noted else [])
    assert ("rec-1" in fresh) is noted  # so the end of the run keeps the note it just wrote


async def test_a_mail_whose_remote_images_are_never_fetched_is_not_noted() -> None:
    notes, _ = await _in_process("html", HTML[0][0], allow_remote_fetch=False)
    assert notes == []


# ---- parsing-service path ------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("content", "noted"), MARKDOWN)
async def test_the_service_markdown_parser_hands_over_the_note(content: str, noted: bool) -> None:
    metadata = (await MarkdownItParser().parse(content.encode(), "a.md")).metadata
    assert metadata.get(INDEXING_NOTE_KEY) == (NOTE if noted else None)


@pytest.mark.parametrize(("content", "noted"), HTML)
async def test_the_service_html_parser_hands_over_the_note(content: str, noted: bool) -> None:
    metadata = (await SelectolaxHtmlParser().parse(content.encode(), "a.html")).metadata
    assert metadata.get(INDEXING_NOTE_KEY) == (NOTE if noted else None)
    mail = (await SelectolaxHtmlParser(allow_remote_fetch=False).parse(content.encode(), "a.msg")).metadata
    assert INDEXING_NOTE_KEY not in mail

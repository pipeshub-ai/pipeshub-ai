"""The chat upload 503s that name the reader's file reach the reader through Node.

Node keeps a 503's words only when ``isReaderWritten`` matches them. A sentence that starts with the uploaded file's
name matches when the rest of it is a tail in ``READER_WRITTEN_FILE_MESSAGES`` (``reader-friendly.ts``). The Python
sentences are f-strings, so no exact-text test catches a wording change on one side: Node would then replace the
sentence with a generic one, silently. These tests build each sentence here and compare its tail with Node's list.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.services.chat_attachments import documents, presentations

if TYPE_CHECKING:
    from collections.abc import Callable

READER_FRIENDLY_TS = Path(__file__).resolve().parents[5] / "nodejs/apps/src/libs/errors/reader-friendly.ts"
FILE_NAME = "Quarterly plan (final).pptx"

SENTENCES: dict[str, Callable[[str], str]] = {
    "presentations.busy": presentations.busy,
    "presentations.unavailable": presentations.unavailable,
    "documents._busy": documents._busy,
    "documents._unavailable": documents._unavailable,
}


def _node_tails() -> list[str]:
    source = READER_FRIENDLY_TS.read_text(encoding="utf-8")
    block = re.search(r"READER_WRITTEN_FILE_MESSAGES\b[^=]*=\s*\[(.*?)\];", source, re.DOTALL)
    assert block, f"READER_WRITTEN_FILE_MESSAGES not found in {READER_FRIENDLY_TS}"
    body = re.sub(r"^\s*//.*$", "", block.group(1), flags=re.MULTILINE)
    return [m.group(2) for m in re.finditer(r"""(["'])((?:\\.|(?!\1).)*)\1""", body)]


def _tail(build: Callable[[str], str]) -> str:
    sentence = build(FILE_NAME)
    assert sentence.startswith(f"{FILE_NAME} "), sentence
    return " ".join(sentence[len(FILE_NAME) + 1:].split())


@pytest.mark.parametrize("name", sorted(SENTENCES))
def test_each_503_sentence_s_tail_is_one_node_passes_on(name: str) -> None:
    assert _tail(SENTENCES[name]) in _node_tails(), (
        f"{name}'s tail is not in READER_WRITTEN_FILE_MESSAGES; Node would replace the sentence"
    )


def test_node_lists_no_tail_python_does_not_build() -> None:
    assert sorted(_node_tails()) == sorted(_tail(build) for build in SENTENCES.values())

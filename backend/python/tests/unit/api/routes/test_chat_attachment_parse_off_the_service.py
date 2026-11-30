"""A chat deck is read in a parse worker, never in the query service's own process.

Counting event-loop turns cannot show this: a parser holding the GIL in a thread still lets the loop run every few
milliseconds. What does show it is structural. After a real upload through the route, in a fresh process, the
parser's libraries must never have been imported there, and the parse must have started a worker process of its
own. The same holds for a Word document, which Docling reads in a worker of its own pool; before that move the DOCX
probe failed (Docling, torch and python-docx loaded in the service, no worker started), which is how the probe is
known to tell the two apart.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support import presentation_decks as decks

_PYTHON_ROOT = Path(__file__).resolve().parents[4]
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _probe(path: Path, mime: str) -> dict:
    out = subprocess.run(
        [sys.executable, "-m", "tests.support.chat_upload_probe", str(path), mime],
        cwd=_PYTHON_ROOT, capture_output=True, text=True, timeout=240, check=False,
    )
    assert out.returncode == 0, out.stderr[-4000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.mark.timeout(300)
def test_a_deck_upload_loads_no_parser_into_the_service_and_parses_in_a_worker(tmp_path: Path) -> None:
    deck = tmp_path / "deck.pptx"
    deck.write_bytes(decks.fidelity_deck())

    probe = _probe(deck, PPTX)

    assert probe["parse_mode"] == "presentation"
    assert probe["loaded"] == []
    assert probe["workers"]
    assert probe["pid"] not in probe["workers"]


@pytest.mark.timeout(300)
@pytest.mark.real_docling
def test_a_docx_upload_loads_no_parser_into_the_service_and_parses_in_a_worker(tmp_path: Path) -> None:
    from tests.unit.modules.parsers.real_files.samples import make_docx

    document = tmp_path / "notes.docx"
    document.write_bytes(make_docx("Heading", ["A paragraph"]))

    probe = _probe(document, DOCX)

    assert probe["parse_mode"] == "docling"
    assert probe["loaded"] == []
    assert probe["workers"]
    assert probe["pid"] not in probe["workers"]

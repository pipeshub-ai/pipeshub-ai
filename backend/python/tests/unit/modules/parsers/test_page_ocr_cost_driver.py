"""The cost job's driver names the organisation and the parser provider on every parse, as the parse route requires."""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from app.services.parsing.interface import ParserProvider

DRIVER = Path(__file__).resolve().parents[3] / "perf" / "parsing_page_ocr_cost_driver.py"


def _driver() -> object:
    spec = importlib.util.spec_from_file_location("parsing_page_ocr_cost_driver", DRIVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_parse_names_the_provider_and_the_organisation(tmp_path: Path) -> None:
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    client = MagicMock()
    client.parse = AsyncMock(return_value=MagicMock(metadata={"ocr_pages": [1]}))
    result = asyncio.run(_driver()._parse_once(client, pdf, "org-1"))
    kwargs = client.parse.await_args.kwargs
    assert kwargs["provider"] == ParserProvider.DEFAULT
    assert kwargs["org_id"] == "org-1"
    assert result["ocr_pages"] == [1]

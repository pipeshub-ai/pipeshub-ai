"""The inventory's Docling model-file check entries match what the scanner counts.

`scan_model_calls` treats every `.complete(` as a model call, so each
`docling_models.complete(...)` a file adds must be recorded in its
`MODEL_CALL_SITES` entry, or the inventory under-reports that file.
"""

from pathlib import Path

import pytest

from app.modules.agents.privacy.inventory import (
    MODEL_CALL_SITES,
    SiteClass,
    scan_model_calls,
)

_PYTHON_ROOT = Path(__file__).resolve().parents[5]

_DOCLING_CHECK_FILES = (
    "app/modules/parsers/pdf/docling_processor.py",
    "app/ai_mode/prefetch.py",
)


@pytest.mark.parametrize("rel", _DOCLING_CHECK_FILES)
def test_docling_check_entry_counts_every_complete_call(rel: str) -> None:
    found = scan_model_calls(_PYTHON_ROOT, include=(str(Path(rel).parent),))
    site = MODEL_CALL_SITES[rel]
    assert site.cls is SiteClass.NOT_MODEL
    assert site.calls == found[rel]

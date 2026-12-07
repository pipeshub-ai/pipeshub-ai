"""A record attached to an indexed twin was read the way the twin was, so it takes the twin's ``isVLMOcrProcessed``."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from tests.unit.events.test_events import (
    _copy,
    _make_event_processor,
    _record_attach,
    _twin,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(("twin_flag", "expected"), [(True, True), (False, False), (None, False)])
async def test_attach_copies_the_twins_ocr_flag(twin_flag: bool | None, expected: bool) -> None:
    ep, _, _, gp = _make_event_processor()
    steps, fields_of, sync = _record_attach(ep, gp, [[_twin(isVLMOcrProcessed=twin_flag)]])

    with sync, patch("app.events.events.get_epoch_timestamp_in_ms", return_value=100):
        result = await ep._check_duplicate_by_md5(b"x", _copy(isVLMOcrProcessed=not expected))

    assert result.skip_indexing is True
    assert fields_of[("status", "r1")]["isVLMOcrProcessed"] is expected

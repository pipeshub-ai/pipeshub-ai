"""A record attached to an indexed twin was read the way the twin was, so it takes the twin's ``isVLMOcrProcessed`` and parse note."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app.utils.user_errors import (
    INDEXING_NOTE_FIELD,
    PDF_PAGE_LIMIT_NOTE,
    page_detection_failed_note,
    unreadable_pages_note,
)
from tests.unit.events.test_events import (
    _copy,
    _make_event_processor,
    _record_attach,
    _twin,
)

#: (organisation, id) of the finished copies these tests take as given: each is of the content its record names.
FINISHED_COPIES = {(twin["orgId"], twin["virtualRecordId"]) for twin in (_twin(),)}


@pytest.mark.usefixtures("finished_copies_are_of_the_content")
@pytest.mark.asyncio
@pytest.mark.parametrize(("twin_flag", "expected"), [(True, True), (False, False), (None, False)])
async def test_attach_copies_the_twins_ocr_flag(twin_flag: bool | None, expected: bool) -> None:
    ep, _, _, gp = _make_event_processor()
    steps, fields_of, sync = _record_attach(ep, gp, [[_twin(isVLMOcrProcessed=twin_flag)]])

    with sync, patch("app.events.events.get_epoch_timestamp_in_ms", return_value=100):
        result = await ep._check_duplicate_by_md5(b"x", _copy(isVLMOcrProcessed=not expected))

    assert result.skip_indexing is True
    assert fields_of[("status", "r1")]["isVLMOcrProcessed"] is expected


_OMITTED = unreadable_pages_note([26, 27])


@pytest.mark.usefixtures("finished_copies_are_of_the_content")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("twin_note", "copy_note", "expected"),
    [
        (_OMITTED, None, _OMITTED),  # the twin's pages not read are the copy's too
        (_OMITTED, page_detection_failed_note(), _OMITTED),  # replaces the copy's own earlier parse note
        (None, _OMITTED, None),  # the twin read the file cleanly: the copy's stale parse note goes
        (PDF_PAGE_LIMIT_NOTE, _OMITTED, None),  # a note that is not a parse's is not copied
        (None, PDF_PAGE_LIMIT_NOTE, ...),  # nor cleared: the field is not written
        (None, None, ...),
    ],
)
async def test_attach_copies_the_twins_parse_note(twin_note: str | None, copy_note: str | None, expected: object) -> None:
    ep, _, _, gp = _make_event_processor()
    steps, fields_of, sync = _record_attach(ep, gp, [[_twin(indexingNote=twin_note)]])

    with sync, patch("app.events.events.get_epoch_timestamp_in_ms", return_value=100):
        result = await ep._check_duplicate_by_md5(b"x", _copy(indexingNote=copy_note))

    assert result.skip_indexing is True
    written = fields_of[("status", "r1")]
    if expected is ...:
        assert INDEXING_NOTE_FIELD not in written
    else:
        assert written[INDEXING_NOTE_FIELD] == expected

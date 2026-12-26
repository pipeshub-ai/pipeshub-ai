"""A journal event Node rewrote after a record delete still folds: the record is known, not citable, and its tool
result reads as unavailable (Node's ``domain/journal-record-redaction.ts``)."""

from __future__ import annotations

import base64

from app.harness.citations import trimmed_only, untrimmed
from harness_core.effects.results import decode_result

PLACEHOLDER = "This result came from a record that was deleted. Its content is no longer available."


def test_a_redacted_entry_is_a_known_record_and_not_a_citable_one() -> None:
    # What Node leaves of a deleted record's entries: ids and labels, marked trimmed.
    data = {
        "records": {
            "v1": {"recordId": "gone", "connector": "KB", "metadata": {"recordId": "gone"}, "trimmed": True},
            "v2": {"recordId": "kept", "content": "text"},
        },
        "finalResults": [{"metadata": {"recordId": "gone"}, "trimmed": True}],
        "knownRecordNames": [{"id": "gone", "name": ""}],
    }

    restored = untrimmed(data)

    assert list(restored["records"]) == ["v2"]
    assert restored["finalResults"] == []
    assert restored["knownRecordIds"] == ["gone"]
    assert set(trimmed_only(data)) == {"records", "finalResults"}


def test_a_redacted_tool_result_decodes_as_a_result() -> None:
    # Node's inline placeholder ref, as `tool.outcome.resultRef.ref` carries it.
    ref = "inline:" + base64.urlsafe_b64encode(b'{"content":"' + PLACEHOLDER.encode() + b'","isError":false}').decode()

    content, is_error = decode_result(base64.urlsafe_b64decode(ref.removeprefix("inline:")))

    assert content == PLACEHOLDER
    assert is_error is False

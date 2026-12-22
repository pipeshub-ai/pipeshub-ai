"""A passage cut to fit the room showed only the start of its block: its record counts as shown in part, so a
whole-document request gets the read, the hint or the partial-answer note, never an answer taken as complete."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from app.agents.chat_modes.evidence import passages_from_units
from app.agents.chat_modes.setup import _shown_coverage, _shown_in_part
from app.utils.chat_helpers import CitationRefMapper, build_block_web_url


def _one_block_report(text: str) -> tuple[dict[str, Any], dict[str, Any]]:
    url = build_block_web_url("https://app.test", "rec-r", 0)
    unit = {"virtual_record_id": "vr-r", "block_web_url": url, "block_index": 0, "content": text,
            "metadata": {"recordId": "rec-r", "recordName": "Report"}}
    record = {"id": "rec-r", "record_name": "Report",
              "block_containers": {"blocks": [{"index": 0, "type": "text", "data": text}], "block_groups": []}}
    return unit, {"vr-r": record}


def _context(unit: dict[str, Any], records: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(tool_state={"final_results": [unit], "virtual_record_id_to_result": records})


def test_a_one_block_report_shown_whole_is_complete() -> None:
    unit, records = _one_block_report("The quarterly report in full. " * 3)
    mapper = CitationRefMapper()
    passages = passages_from_units([unit], records, mapper, max_tokens=2_000)
    assert not passages[0].trimmed
    assert _shown_coverage(_context(unit, records), passages, mapper) == {"rec-r": (1, 1)}
    assert _shown_in_part(_context(unit, records), passages, mapper) == set()


def test_a_one_block_report_cut_to_fit_is_shown_in_part() -> None:
    unit, records = _one_block_report(" ".join(f"Finding {i}: tide level {i % 9} m." for i in range(600)))
    mapper = CitationRefMapper()
    passages = passages_from_units([unit], records, mapper, max_tokens=200, trim_first=True)
    assert passages and passages[0].trimmed
    assert _shown_coverage(_context(unit, records), passages, mapper) == {"rec-r": (0, 1)}
    assert _shown_in_part(_context(unit, records), passages, mapper) == {"rec-r"}


def test_a_block_retrieval_already_cut_is_shown_in_part() -> None:
    # Retrieval cut the report's only block to fit (`text_cut`); the passage fits as it is, but it is only a start.
    from app.modules.retrieval.context.evidence import TEXT_CUT_KEY

    unit, records = _one_block_report("The quarterly report, its start only.")
    unit[TEXT_CUT_KEY] = True
    mapper = CitationRefMapper()
    passages = passages_from_units([unit], records, mapper, max_tokens=2_000)
    assert passages[0].trimmed
    assert _shown_in_part(_context(unit, records), passages, mapper) == {"rec-r"}

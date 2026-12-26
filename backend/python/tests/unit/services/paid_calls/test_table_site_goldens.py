"""Every table purpose renders exactly what its site rendered before the paid-call endpoint was added.

``golden/table_site_keys.json`` was recorded on the commit before the paid-call endpoint was added (796355926b) by
``golden/record_table_site_keys.py``, which drives each site through the entry point that tree has and records the paid-cache
key it computes: the kind, the model identity and the digests of the template, the rendered prompt and the parameters. Core
runs the site's own function, so the same script on this tree must give the same keys: the cache of a record written by the
pre-change build keeps hitting.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.paid_calls.interface import TablePurpose
from app.services.paid_calls.table_sites import sites
from tests.unit.services.paid_calls.golden.record_table_site_keys import record

GOLDEN = json.loads((Path(__file__).parent / "golden" / "table_site_keys.json").read_text())

#: The golden case that records each purpose's key (``excel_header_generation`` has three).
PURPOSE_CASES = {
    TablePurpose.CSV_HEADER_DETECTION: ["csv_header_detection"],
    TablePurpose.CSV_HEADER_GENERATION: ["csv_header_generation"],
    TablePurpose.CSV_SUMMARY: ["csv_summary"],
    TablePurpose.EXCEL_HEADER_DETECTION: ["excel_header_detection"],
    TablePurpose.EXCEL_HEADER_GENERATION: ["excel_header_generation_0", "excel_header_generation_1", "excel_header_generation_2"],
    TablePurpose.EXCEL_SUMMARY: ["excel_summary"],
    TablePurpose.TABLE_FIRST: ["table_first", "table_first_known_headers"],
    TablePurpose.TABLE_SUMMARY_HEADERS: ["table_summary_headers", "table_summary_headers_known"],
    TablePurpose.TABLE_ROWS: ["table_rows"],
}


@pytest.fixture(scope="module")
def current() -> list[dict]:
    return record()


def test_the_goldens_cover_all_nine_purposes_and_the_registry_and_the_enum_name_the_same_ones() -> None:
    """The enum, the registry and the goldens name the same 9 purposes; each has one site and one schema."""
    assert len(TablePurpose) == 9
    assert set(sites()) == set(TablePurpose) == set(PURPOSE_CASES)
    recorded = {c["case"] for c in GOLDEN}
    assert recorded == {case for cases in PURPOSE_CASES.values() for case in cases}
    for purpose, site in sites().items():
        assert callable(site.run) and site.variables, purpose


def test_every_golden_case_recorded_at_least_one_key() -> None:
    assert all(c["keys"] for c in GOLDEN), [c["case"] for c in GOLDEN if not c["keys"]]


@pytest.mark.parametrize("case", [c["case"] for c in GOLDEN])
def test_the_paid_cache_key_of_each_site_is_the_one_the_pre_change_build_computed(current, case: str) -> None:
    now = {c["case"]: c["keys"] for c in current}
    then = {c["case"]: c["keys"] for c in GOLDEN}
    assert now[case] == then[case]


def test_excel_header_generation_rebuilds_each_turn_from_the_earlier_attempts() -> None:
    """With 0, 1 and 2 earlier wrong answers the conversation core rebuilds from ``prior`` is the one the parser built
    turn by turn: each attempt has its own key, and no two are equal (the reflection turns are in the prompt)."""
    by_case = {c["case"]: c["keys"] for c in GOLDEN}
    assert [len(by_case[f"excel_header_generation_{n}"]) for n in range(3)] == [1, 2, 3]
    third = by_case["excel_header_generation_2"]
    assert len({k["input_digest"] for k in third}) == 3


def test_negative_control_an_edit_of_a_parameter_changes_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The comparison above is sensitive: a changed ``flow`` tag moves ``params_digest`` and fails it."""
    from app.utils import table_enrichment as te

    monkeypatch.setattr(te, "_FLOW_ROWS", te._FLOW_ROWS + "x")
    changed = {c["case"]: c["keys"] for c in record()}
    assert changed["table_rows"] != {c["case"]: c["keys"] for c in GOLDEN}["table_rows"]

"""The lane tests' child-process helper says why a child that printed nothing ended."""

from __future__ import annotations

import pytest

from tests.unit.lane_gauge import first_line, reap, start_role


def test_a_child_that_dies_before_it_prints_is_reported_with_its_exit_code_and_what_it_said(tmp_path) -> None:
    # a budget directory that is a file: the child cannot open its budget and ends with a traceback
    broken = tmp_path / "notadir"
    broken.write_text("x")
    proc = start_role("live", {"dir": str(broken), "lanes": 8})
    try:
        with pytest.raises(AssertionError, match=r"(?s)printed nothing.*exit 1.*(NotADirectory|Error)"):
            first_line(proc)
    finally:
        reap(proc)

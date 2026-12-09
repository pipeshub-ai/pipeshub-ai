"""The cost job's driver and budget checks: the organisation and provider on every parse, a per-case memory peak, and
budgets that reject an incomplete measurement."""
from __future__ import annotations

import asyncio
import importlib.util
import io
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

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


def _run_main(module: object, tmp_path: Path) -> tuple[dict, list[str]]:
    """``main`` over three empty PDFs with a fake client, ``memory.peak`` in a temp file; the opens of that file."""
    for name in ("image_100", "long_3000", "many_candidates_400"):
        (tmp_path / f"{name}.pdf").write_bytes(b"%PDF-1.4")
    peak = tmp_path / "memory.peak"
    peak.write_text("4096\n")
    client = MagicMock()
    client.parse = AsyncMock(return_value=MagicMock(metadata={}))
    opened: list[str] = []
    real_os_open, real_io_open = os.open, io.open

    def os_open(path: object, *args: object, **kwargs: object) -> int:
        opened.append(str(path))
        return real_os_open(path, *args, **kwargs)

    def io_open(path: object, *args: object, **kwargs: object) -> object:
        opened.append(str(path))
        return real_io_open(path, *args, **kwargs)

    with patch.object(module, "CGROUP_PEAK", peak), patch.object(module, "CGROUP_MAX", tmp_path / "memory.max"), \
         patch.object(module, "_client", AsyncMock(return_value=client)), \
         patch("os.open", os_open), patch("io.open", io_open):
        out = asyncio.run(module.main(tmp_path, 2))
    return out, [p for p in opened if p == str(peak)]


def test_each_case_resets_and_reads_its_peak_through_one_descriptor(tmp_path: Path) -> None:
    # A reset holds only for reads through the descriptor that wrote it: a second open would read the container's peak.
    out, opens = _run_main(_driver(), tmp_path)
    assert len(opens) == 3, f"{len(opens)} opens of memory.peak for 3 cases"
    assert {case["peak_scope"] for case in out["cases"].values()} == {"case"}
    assert all(isinstance(case["memory_peak"], int) for case in out["cases"].values())


def test_a_refused_reset_is_reported_not_hidden(tmp_path: Path) -> None:
    module = _driver()
    real_write = os.write

    def refuse(fd: int, data: bytes) -> int:
        if data == b"0":
            raise OSError("reset not supported")
        return real_write(fd, data)

    with patch("os.write", refuse):
        out, _ = _run_main(module, tmp_path)
    assert {case["peak_scope"] for case in out["cases"].values()} == {"container"}


def _budget() -> object:
    from tests.perf import test_parsing_page_ocr_cost as budget

    return budget


def test_the_deadline_is_the_records_pdf_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PDF_RECORD_PROCESSING_TIMEOUT", raising=False)
    assert _budget()._deadline() == 5400.0
    monkeypatch.setenv("PDF_RECORD_PROCESSING_TIMEOUT", "7200")
    assert _budget()._deadline() == 7200.0


def _arm(note: str | None, ocr_pages: list[int], peak: int = 3 << 30) -> list[dict]:
    parse = {"ocr_pages": ocr_pages, "note": note, "ocr_provider": None}
    case = {"wall_seconds": 1.0, "memory_peak": peak, "runs": [parse]}
    return [{"memory_max": 8 << 30, "cases": dict.fromkeys(("image_100", "long_3000", "many_candidates_400"), case)}]


def test_a_truncated_over_cap_note_fails_and_the_complete_one_passes() -> None:
    from app.utils.user_errors import unreadable_pages_note
    from tests.support.page_ocr_fixtures import planned_big

    budget = _budget()
    _, textless = planned_big("many_candidates_400")
    read = textless[:25]
    complete = unreadable_pages_note(textless[25:])
    budget.test_many_candidates_cost_detection_time_within_five_percent_of_the_deadline(_arm(complete, read), _arm(None, []))
    truncated = unreadable_pages_note(textless[25:26])
    with pytest.raises(AssertionError):
        budget.test_many_candidates_cost_detection_time_within_five_percent_of_the_deadline(_arm(truncated, read), _arm(None, []))


def test_a_branch_peak_under_the_baseline_is_within_budget_and_the_arms_are_told_apart_by_what_they_read() -> None:
    # Mutation: the old lower bound (branch peak >= baseline peak) fails the first call.
    budget = _budget()
    budget.test_the_heavy_ceiling_stays_inside_the_container_memory(_arm(None, [1], peak=3 << 30))
    budget.test_the_baseline_reads_no_page_by_ocr(_arm(None, []))
    with pytest.raises(AssertionError):
        budget.test_the_baseline_reads_no_page_by_ocr(_arm("Text on page 3 could not be fully read.", [3]))


def test_a_read_only_cgroup_still_reports_the_containers_peak(tmp_path: Path) -> None:
    # A container mounts /sys/fs/cgroup read-only: the peak is read, not lost, and said to cover the container.
    module = _driver()
    real_open = os.open

    def read_only(path: object, flags: int, *args: object) -> int:
        if str(path).endswith("memory.peak") and flags & os.O_RDWR:
            raise OSError(30, "Read-only file system")
        return real_open(path, flags, *args)

    with patch("os.open", read_only):
        out, _ = _run_main(module, tmp_path)
    assert {case["peak_scope"] for case in out["cases"].values()} == {"container"}
    assert {case["memory_peak"] for case in out["cases"].values()} == {4096}

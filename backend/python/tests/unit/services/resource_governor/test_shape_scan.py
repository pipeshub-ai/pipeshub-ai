"""The whole-file density scan of a spooled text record: exact counts, in pieces, and every failure is "no density"."""
from __future__ import annotations

import json
import logging
import sys
from typing import TYPE_CHECKING

import pytest

from app.services.resource_governor import shape_scan
from app.services.resource_governor.shape_estimate import Basis, estimate
from app.services.resource_governor.shape_scan import ScanResult, scan_file, scan_spool
from tests.support.log_capture import assert_not_logged
from tests.support.settle import settle

if TYPE_CHECKING:
    from pathlib import Path

MIB = 2**20


def _write(tmp_path: Path, data: bytes) -> str:
    path = tmp_path / "spool.bin"
    path.write_bytes(data)
    return str(path)


def _md_reference(data: bytes) -> float:
    return (data.count(b"\n") + 2 * data.count(b"\n- ")) / len(data)


def test_densities_count_what_the_measured_relation_names(tmp_path: Path) -> None:
    csv = b"a,b\n1,2\n3,4\n"
    assert scan_file(_write(tmp_path, csv), "csv").density == 3 / len(csv)
    html = b"<p>x</p><br/>"
    assert scan_file(_write(tmp_path, html), "html").density == 3 / len(html)
    doc = b'{"a": 1, "b": {"c": 2}}'
    assert scan_file(_write(tmp_path, doc), "json").density == 3 / len(doc)
    md = b"# t\n\n- a\n- b\ntext\n"
    assert scan_file(_write(tmp_path, md), "md").density == _md_reference(md)
    assert scan_file(_write(tmp_path, md), "txt").density == _md_reference(md)  # txt is md's parser


def test_md_list_start_across_two_pieces_counts_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = (b"abc\n- item\n" * 50) + b"\n- tail\n"
    expected = _md_reference(data)
    for piece in (1, 2, 3, 5, 7, 11, 4096):  # every split of "\n", "-", " " across a boundary occurs
        monkeypatch.setattr(shape_scan, "PIECE_BYTES", piece)
        assert scan_file(_write(tmp_path, data), "md").density == pytest.approx(expected), piece


def test_a_multibyte_character_across_pieces_is_valid_utf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = ("é,ü\n" * 40).encode()
    monkeypatch.setattr(shape_scan, "PIECE_BYTES", 3)
    assert scan_file(_write(tmp_path, data), "csv").density == 40 / len(data)


@pytest.mark.parametrize("data", [b"a,b\n\xff\xfe,2\n", "x,y\n".encode("utf-16"), b"a,\xc3"])
def test_text_that_is_not_utf8_has_no_density(tmp_path: Path, data: bytes) -> None:  # not scanned: the dense row
    assert scan_file(_write(tmp_path, data), "csv") == ScanResult(None, "encoding")


def test_an_empty_file_has_density_zero(tmp_path: Path) -> None:
    assert scan_file(_write(tmp_path, b""), "csv").density == 0.0


def test_a_scan_past_its_deadline_gives_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shape_scan, "PIECE_BYTES", 4)
    assert scan_file(_write(tmp_path, b"a\n" * 100), "csv", timeout=-1.0) == ScanResult(None, "timeout")


def test_a_missing_file_has_no_density(tmp_path: Path) -> None:
    assert scan_file(str(tmp_path / "gone"), "csv") == ScanResult(None, "error")


def test_markdown_without_numpy_has_no_density_and_the_others_do_not_need_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "numpy", None)
    assert scan_file(_write(tmp_path, b"a\n- b\n"), "md") == ScanResult(None, "numpy")
    assert scan_file(_write(tmp_path, b"a\nb\n"), "csv").density == 0.5


def test_a_reader_that_is_not_scanned_says_so(tmp_path: Path) -> None:
    assert scan_file(_write(tmp_path, b"x"), "pdf") == ScanResult(None, "unsupported")


async def test_the_async_scan_runs_in_a_thread_and_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = _write(tmp_path, b"a\nb\n")
    assert (await settle(scan_spool(path, "csv"))).density == 0.5

    def boom(*_a: object, **_k: object) -> ScanResult:
        raise RuntimeError("disk")

    # The reasons already reported are process-wide: a fresh set, so this test neither inherits nor leaves one.
    monkeypatch.setattr(shape_scan, "_reported", set())
    monkeypatch.setattr(shape_scan, "scan_file", boom)
    with caplog.at_level(logging.WARNING, logger=shape_scan._logger.name):
        assert await settle(scan_spool(path, "csv")) == ScanResult(None, "error")
        assert await settle(scan_spool(path, "csv")) == ScanResult(None, "error")
    said = [r for r in caplog.records if r.getMessage() == "shape_scan.unavailable"]
    assert len(said) == 1, "a reason is reported once per process"
    assert getattr(said[0], "cause", None) == "error"
    assert_not_logged(said, str(path), "disk")


# -- json lists: the density counts a quarter of every `[` next to the colons, so shapes with no key-value
# pairs are no longer "density 0". The four shapes are the doc's "JSON lists" (same generators as ``tests/perf/parse_bench/shape_files``, a few MiB). --


def _items(rows: list) -> bytes:
    return b'{"items":[' + json.dumps(rows, separators=(",", ":"))[1:-1].encode() + b"]}"


def _rng():  # noqa: ANN202
    import random

    return random.Random(1)


JSON_LIST_SHAPES = {  # name -> (rows, measured MiB at 16 MiB of file: the doc's "JSON lists")
    "SA": (lambda r: _items([[r.randint(0, 9)] for _ in range(60000)]), 911),
    "SAA": (lambda r: _items([[[r.randint(0, 9)]] for _ in range(60000)]), 1146),
    "SN": (lambda r: _items([[r.randint(0, 9) for _ in range(3)] for _ in range(45000)]), 484),
    "SS": (lambda r: _items(["".join(r.choice("abcdefgh") for _ in range(r.randint(2, 4))) for _ in range(90000)]), 261),
}


@pytest.mark.parametrize("name", sorted(JSON_LIST_SHAPES))
def test_json_list_shapes_are_estimated_at_or_above_their_measured_cost(tmp_path: Path, name: str) -> None:
    make, measured_16mib = JSON_LIST_SHAPES[name]
    data = make(_rng())
    density = scan_file(_write(tmp_path, data), "json").density
    est = estimate("json", 16 * MIB, density)
    assert est.basis == Basis.SCANNED.value
    assert est.tree_bytes / MIB >= measured_16mib * 0.99  # the envelope touches its tightest cell
    assert est.reservation_bytes / MIB >= measured_16mib * 1.2


def test_json_brackets_weigh_a_quarter_of_a_colon(tmp_path: Path) -> None:
    doc = b'{"a":[1,[2],[[3]]],"b":1}'
    assert scan_file(_write(tmp_path, doc), "json").density == (2 + 0.25 * 4) / len(doc)


# -- markdown: every list marker counts as the `- ` of the measured corpora --


def _qa_md(line: bytes, mib: int = 6) -> bytes:
    return line * (mib * MIB // len(line))


@pytest.mark.parametrize(
    ("line", "measured_mib"),
    [  # a 6 MiB file parsed by MarkdownItParser, peak over the pre-parse baseline (the doc's "Held-out and mixed shapes")
        (b"- item text here\n", 1528), (b"* item text here\n", 1528), (b"+ item text here\n", 1528), (b"1. item text here\n", 1445),
    ],
)
def test_every_list_marker_is_estimated_at_or_above_the_measured_peak(tmp_path: Path, line: bytes, measured_mib: int) -> None:
    data = _qa_md(line)
    density = scan_file(_write(tmp_path, data), "md").density
    est = estimate("md", len(data), density)
    assert est.tree_bytes / MIB >= measured_mib / 1.25
    assert est.reservation_bytes / MIB >= measured_mib / 1.25


def _md_regex_reference(data: bytes) -> float:
    import re

    marker = re.compile(rb"(?m)^[ \t]{0,32}(?:[-*+]|[0-9]{1,9}[.)]) ")
    return (data.count(b"\n") + 2 * len(marker.findall(data))) / len(data)


MD_LINES = [
    b"- a\n", b"* b\n", b"+ c\n", b"1. d\n", b"12) e\n", b"  - nested\n", b"\t* tab\n", b" " * 33 + b"- too deep\n",
    b"-x\n", b"- \n", b"text - not a list\n", b"1234567890. ten digits\n", b"123456789. nine\n", b"\n", b"a 1. b\n",
    b"x\r\n- y\r\n", b"1.x\n", b"--- \n",
]


def test_list_starts_match_a_regex_reference_at_every_piece_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import random

    rng = random.Random(7)
    for _ in range(40):
        data = b"".join(rng.choice(MD_LINES) for _ in range(rng.randint(1, 80)))
        for piece in (1, 2, 5, 63, 64, 65, 4096):
            monkeypatch.setattr(shape_scan, "PIECE_BYTES", piece)
            assert scan_file(_write(tmp_path, data), "md").density == pytest.approx(_md_regex_reference(data)), (piece, data)


def test_a_list_start_at_the_start_of_the_file_and_after_indentation_counts(tmp_path: Path) -> None:
    for data, starts in ((b"- a", 1), (b"- a b", 1), (b"x\n  - a\n", 1), (b"x\n\t1. a\n", 1), (b"1) a\n", 1)):
        assert scan_file(_write(tmp_path, data), "md").density == (data.count(b"\n") + 2 * starts) / len(data), data


def test_the_scan_is_wanted_only_while_a_governor_runs() -> None:
    assert shape_scan.wanted() is False
    shape_scan.governor_started()
    try:
        assert shape_scan.wanted() is True
    finally:
        shape_scan.governor_stopped()
    assert shape_scan.wanted() is False

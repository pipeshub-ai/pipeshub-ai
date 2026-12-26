"""The measured relation of a spooled record's parse memory to its size and density, and what it admits and refuses.

The densities and sizes below are the measured 190 MiB shapes of docs/parse-memory-estimate.md ("Held-out and mixed shapes");
the figures are the table's, so a change to a row fails here and needs a new measurement.
"""
from __future__ import annotations

import math

import pytest

from app.services.resource_governor import shape_estimate as se
from app.services.resource_governor.shape_estimate import Basis, Column, estimate

MIB = 2**20
GIB = 2**30
SIZE = 190 * MIB
LIMIT = 8 * GIB  # the 8 GiB container of the measurements
IDLE = 248 * MIB  # the idle baseline of the measurement host (the governor's own is measured at run time)

# The 190 MiB shapes that were OOM-killed (or predicted above the limit from their 30 MiB cost): (reader, density).
KILLED = [
    ("csv", 0.0148), ("csv", 0.0235), ("csv", 0.0312), ("csv", 0.0333),
    ("html", 0.0363), ("html", 0.0464), ("html", 0.1604), ("html", 0.1213), ("html", 0.0619), ("html", 0.1004),
    ("md", 0.0321), ("md", 0.0312), ("md", 0.0946), ("md", 0.1953), ("md", 0.0474), ("md", 0.0310), ("md", 0.0379),
    ("md", 0.1200),
    ("json", 0.0755), ("json", 0.1538),
]
# The 190 MiB shapes that completed, with the measured peak (MiB, cold-inclusive).
COMPLETING = [
    ("csv", 0.0013, 1617), ("csv", 0.0089, 5559), ("html", 0.0108, 2597), ("md", 0.0037, 2970),
    ("json", 0.0215, 4027), ("json", 0.0035, 1796), ("json", 0.0024, 1964), ("json", 0.0042, 2411),
]
CSV_H = ("csv", 0.0102, 6080)  # completed at 6080 MiB; its unmargined estimate is above the line: a known false refusal
# json G (held out) completed at 6406 MiB. With the bracket term in the density (0.0419) its
# estimate is 7517 MiB, above the line: the second known false refusal (measured / estimate 0.85, inside the envelope).
JSON_G = ("json", 0.0419, 6406)


def _refused(reader: str, density: float, size: int = SIZE) -> bool:
    est = estimate(reader, size, density)
    assert est is not None
    return est.refusal(size, IDLE, LIMIT) is not None


@pytest.mark.parametrize(("reader", "density"), KILLED)
def test_every_killed_190mib_shape_is_refused(reader: str, density: float) -> None:
    assert _refused(reader, density)


@pytest.mark.parametrize(("reader", "density", "measured_mib"), COMPLETING)
def test_every_completing_190mib_shape_under_its_line_is_admitted(reader, density, measured_mib) -> None:
    est = estimate(reader, SIZE, density)
    assert est.refusal(SIZE, IDLE, LIMIT) is None
    # No completed record is under-reserved, and the unmargined figure is within the measured error of the peak.
    assert est.reservation_bytes / MIB >= measured_mib
    assert est.tree_bytes / MIB >= measured_mib / 1.07


def test_csv_h_is_the_listed_false_refusal() -> None:
    reader, density, measured = CSV_H
    assert _refused(reader, density)  # the line is the safe side
    assert measured < 0.84 * LIMIT / MIB  # it did complete


def test_json_g_is_the_second_listed_false_refusal() -> None:
    reader, density, measured = JSON_G
    assert _refused(reader, density)
    assert measured < 0.84 * LIMIT / MIB
    assert measured <= estimate(reader, SIZE, density).reservation_bytes / MIB  # still inside the 1.25 envelope


def test_refusal_line_per_reader_family() -> None:
    assert se.REFUSE_FRACTION == {"csv": 0.84, "json": 0.84, "md": 0.80, "html": 0.80}
    # An estimate at 0.82 of the limit: refused for md and html, admitted for csv and json.
    for reader, refused in (("md", True), ("html", True), ("csv", False), ("json", False)):
        est = se.Estimate(reader, "scanned", 0.0, 0, int(0.82 * LIMIT) - IDLE, se.REFUSE_FRACTION[reader])
        assert (est.refusal(SIZE, IDLE, LIMIT) is not None) is refused


def test_the_refusal_names_the_size_and_the_limit_and_uses_the_idle_baseline() -> None:
    est = estimate("csv", SIZE, 0.0312)
    refusal = est.refusal(SIZE, IDLE, LIMIT)
    assert refusal is not None and refusal.needed_bytes == est.tree_bytes + IDLE
    text = refusal.reason()
    assert "190 MiB" in text and "8.0 GiB" in text
    # The idle baseline is part of the sum: an estimate that fits alone is refused with a large baseline.
    fits = estimate("csv", SIZE, 0.0089)
    assert fits.refusal(SIZE, IDLE, LIMIT) is None
    assert fits.refusal(SIZE, int(1.5 * GIB), LIMIT) is not None


def test_a_limit_of_16_gib_admits_what_8_gib_refuses() -> None:
    est = estimate("csv", SIZE, 0.0102)
    assert est.refusal(SIZE, IDLE, 8 * GIB) is not None
    assert est.refusal(SIZE, IDLE, 16 * GIB) is None
    assert est.refusal(SIZE, IDLE, None) is None  # an unknown limit admits


def test_failed_scan_uses_the_dense_end_and_never_refuses() -> None:  # a refusal needs a completed scan
    for reader in ("csv", "html", "md", "json", "txt"):
        scanned = estimate(reader, SIZE, 0.0)
        dense = estimate(reader, SIZE, None)  # no density: the scan failed
        assert dense.basis == Basis.DENSE_END.value and dense.density is None
        assert dense.reservation_bytes > scanned.reservation_bytes
        assert dense.refusal(SIZE, IDLE, 1 * GIB) is None
    for bad in (-1.0, math.nan):
        assert estimate("csv", SIZE, bad).basis == Basis.DENSE_END.value


def test_size_only_figure_is_the_median_shape_not_the_dense_end() -> None:
    for reader in ("csv", "html", "md", "json"):
        size_only = estimate(reader, SIZE, basis=Basis.SIZE_ONLY)
        median = estimate(reader, SIZE, se.MEDIAN_DENSITY[reader])
        assert size_only.reservation_bytes == median.reservation_bytes
        assert size_only.refusal(SIZE, IDLE, 1 * GIB) is None
    # The dense end of csv at 190 MiB is 31 GB: never the pre-download figure.
    assert estimate("csv", SIZE, basis=Basis.SIZE_ONLY).reservation_bytes < 10 * GIB < estimate("csv", SIZE, None).reservation_bytes


def test_txt_takes_the_md_table() -> None:
    for density in (0.0, 0.0037, 0.05, 0.3):
        txt, md = estimate("txt", SIZE, density), estimate("md", SIZE, density)
        assert (txt.reservation_bytes, txt.tree_bytes, txt.refuse_fraction) == (md.reservation_bytes, md.tree_bytes, 0.80)
    assert se.table_reader("txt") == "md"


def test_unmeasured_readers_are_unshaped() -> None:
    for reader in ("log", "code", "tsv", "mdx", "plain_text", "yaml", None, ""):
        assert estimate(reader, SIZE, 0.5) is None


def test_beyond_the_last_breakpoint_the_fitted_line_wins() -> None:
    row = se._TREE["csv"]
    last_d, last_slope = row.breakpoints[-1]
    assert se.slope(row, last_d) == last_slope
    assert se.slope(row, 0.2) == pytest.approx(row.line_a + row.line_b * 0.2)  # 822, not the flat 131
    assert se.slope(row, 0.2) > 6 * last_slope
    assert se.slope(row, 0.0001) == row.breakpoints[0][1]  # flat below the first


@pytest.mark.parametrize("reader", ["csv", "html", "md", "json"])
def test_slope_is_monotone_in_density(reader: str) -> None:
    row = se._TREE[reader]
    densities = [i / 1000 for i in range(0, 400)]
    slopes = [se.slope(row, d) for d in densities]
    assert slopes == sorted(slopes)
    sizes = [estimate(reader, s * MIB, 0.01).reservation_bytes for s in (1, 10, 30, 100, 190)]
    assert sizes == sorted(sizes)


def test_table_matches_the_reports_margined_t10_rows() -> None:
    """The margined table, rounded, as the doc prints it: our unmargined rows x MARGIN agree to the printed digit (json is checked below)."""
    t10 = {
        "csv": (45, [10, 42, 73, 116, 164]), "html": (37, [19, 49, 53, 142, 166]),
        "md": (63, [22, 86, 86, 94, 166, 338]),
    }
    for reader, (intercept, slopes) in t10.items():
        row = se._TREE[reader]
        assert row.intercept_mib * se.MARGIN == pytest.approx(intercept, abs=1)  # the printed figure is rounded
        assert [s * se.MARGIN for _, s in row.breakpoints] == pytest.approx(slopes, abs=1)


def test_pinned_readers() -> None:
    """A reader added to or removed from the table needs a measurement (re-measure trigger)."""
    assert set(se._TREE) == {"csv", "html", "md", "json"}
    assert set(se._PARENT) == {"csv", "html", "json"}  # md and txt are admitted on the tree in every mode
    assert set(se._BINARY_TREE) == {"pdf", "docx", "pptx", "xlsx"} == set(se._BINARY_PARENT)
    assert set(se.DENSITY_BYTES) == set(se._TREE)
    from app.events.events import FILE_READING_ROUTES

    assert {r.value for r in FILE_READING_ROUTES} == set(se.BINARY_READERS)


def test_admission_column_follows_who_charges_the_workers_and_refusal_is_always_the_tree() -> None:
    tree = estimate("csv", 30 * MIB, 0.0089, column=Column.TREE)
    parent = estimate("csv", 30 * MIB, 0.0089, column=Column.PARENT)
    assert parent.reservation_bytes < tree.reservation_bytes
    assert parent.tree_bytes == tree.tree_bytes


# -- the binary readers: cold rows of the doc's "Binary readers" --


@pytest.mark.parametrize(
    ("reader", "size_mib", "cold_mib"),
    [  # first record, spooled file, tree: margined figure at 1, 30 and 190 MiB
        ("pdf", 1, 1356.1), ("pdf", 30, 1356.1), ("pdf", 190, 2422.2),
        ("docx", 1, 498.5), ("docx", 30, 588.0), ("docx", 190, 1457.2),
        ("pptx", 1, 465.9), ("pptx", 30, 585.7), ("pptx", 190, 1466.3),
        ("xlsx", 1, 199.3), ("xlsx", 30, 1487.8),
    ],
)
def test_binary_rows_are_the_cold_measured_rows(reader: str, size_mib: int, cold_mib: float) -> None:
    est = estimate(reader, size_mib * MIB, column=Column.TREE)
    assert est.reservation_bytes / MIB == pytest.approx(cold_mib, rel=0.01)
    assert est.refuse_fraction is None  # binary readers are admitted, never refused on shape


def test_spooled_pdf_reserves_less_than_the_same_pdf_in_memory_by_the_measured_difference() -> None:
    size = 190 * MIB
    spooled = estimate("pdf", size).reservation_bytes
    in_memory = int(se.MARGIN * se._binary_mib(se.BYTES_TREE_PDF, 190) * MIB)
    assert in_memory / MIB == pytest.approx(2859.6, rel=0.01)  # the same PDF read into memory, at 190 MiB
    assert in_memory - spooled >= 0.9 * (2859.6 - 2422.2) * MIB
    # Not compared against the flat factor 4: the cold row is far above it.
    assert spooled > 4 * size


def test_flat_factor_is_not_the_floor_of_a_measured_reader() -> None:
    assert estimate("docx", 30 * MIB).reservation_bytes > 4 * 30 * MIB


@pytest.mark.parametrize("reader", ["md", "txt"])
@pytest.mark.parametrize("density", [0.0037, 0.0312, 0.12])
def test_markdown_and_txt_are_admitted_on_the_tree_column_in_lanes_mode(reader: str, density: float) -> None:
    tree = estimate(reader, 30 * MIB, density, column=Column.TREE)
    lanes = estimate(reader, 30 * MIB, density, column=Column.PARENT)
    assert lanes.reservation_bytes == tree.reservation_bytes
    # The other text readers do take the cheaper parent column there.
    assert estimate("csv", 30 * MIB, 0.0089, column=Column.PARENT).reservation_bytes < estimate("csv", 30 * MIB, 0.0089).reservation_bytes


def test_json_row_is_the_round_3_fit_of_the_list_shapes() -> None:
    """The doc's "JSON lists" fit: nine fit shapes, w = 0.25, envelope intercept 11 MiB and the running-max breakpoints."""
    row = se._TREE["json"]
    assert se.JSON_BRACKET_WEIGHT == 0.25
    assert row.intercept_mib == 11.0
    assert row.breakpoints == (
        (0.0, 15.6), (0.0024, 15.6), (0.0042, 15.6), (0.0215, 22.9), (0.0313, 30.5), (0.0625, 57.0),
        (0.0755, 57.0), (0.0833, 71.6), (0.1538, 140.8),
    )
    assert (row.line_a, row.line_b) == (17.76, 800.1)
    assert se._PARENT["json"] is row


# The nine fit shapes' measured costs (MiB, cold-inclusive tree; the doc's "JSON lists"): every one is inside the
# unmargined estimate, so inside the 1.25 reservation with room.
JSON_CELLS = [  # (shape, density, size MiB, measured)
    ("SA", 0.0625, 16, 911), ("SA", 0.0625, 30, 1708), ("SAA", 0.0833, 16, 1146), ("SAA", 0.0833, 30, 2147),
    ("SN", 0.0313, 16, 484), ("SN", 0.0313, 30, 916), ("SS", 0.0, 16, 261), ("SS", 0.0, 30, 467),
    ("T", 0.0024, 30, 310), ("A", 0.0215, 30, 686), ("N", 0.0755, 30, 1464), ("V", 0.0042, 30, 403), ("K", 0.1538, 30, 4223),
    ("G", 0.0421, 30, 1065), ("MIX", 0.0035, 30, 323),
]


@pytest.mark.parametrize(("shape", "density", "size_mib", "measured"), JSON_CELLS)
def test_json_cells_are_inside_the_envelope(shape: str, density: float, size_mib: int, measured: int) -> None:
    est = estimate("json", size_mib * MIB, density)
    assert measured <= est.tree_bytes / MIB * 1.01  # the envelope (unmargined) holds each cell, to the printed digit
    assert measured <= est.reservation_bytes / MIB

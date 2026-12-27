"""
Layout region extraction from a pdfplumber Page.

Handles single-column and two-column page layouts. When the page is
detected to have two columns, line-grouping, block-segmentation, and
reading order all become column-aware so that:

  * Words on opposite sides of the gutter are never merged into one
    line (unless they form a genuine full-width run with uniform spacing,
    e.g. a heading).
  * A wide heading/table/figure cannot swallow column blocks via the
    open-blocks attachment heuristic.
  * Reading order is left column top-to-bottom, then right column,
    with full-width elements interleaved at their y position.

Single-column pages take exactly the same path as before -- the new
machinery is gated on a `gutter_x` that is `None` unless column
detection actually finds two columns.
"""

import io
import logging
import re
import weakref
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from enum import Enum
from itertools import combinations
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np
from pdfminer.pdfdevice import PDFDevice
from pdfminer.pdfinterp import PDFPageInterpreter
from pdfplumber import utils as pdfplumber_utils
from pdfplumber.page import CroppedPage
from PIL import Image

from app.modules.parsers.pdf.table_rows import band_lines, split_band_records
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from pdfplumber.page import Page
    from pdfplumber.table import Row, Table

    from app.modules.parsers.pdf.table_hybrid_emit import TableEmitter
    from app.modules.parsers.pdf.table_hybrid_flow import TableJobCollector

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #

class LayoutRegionType(str, Enum):
    TEXT = "text"
    TABLE = "table"
    IMAGE = "image"
    LIST = "list"


@dataclass
class LayoutRegion:
    type: LayoutRegionType
    bbox: Tuple[float, float, float, float]  # (x0, y0, x1, y1) in PDF points
    text: str = ""
    font_size: float = 0.0
    is_bold: bool = False
    image_data: Optional[bytes] = None
    image_ext: str = "png"
    table_grid: Optional[List[List[str]]] = None
    # TABLE only: (top, bottom) in PDF points of each table_grid row, or None when the grid's row geometry is unknown.
    table_row_spans: Optional[list[tuple[float, float]]] = None
    list_items: List[str] = field(default_factory=list)
    # Box from the layout model; it already spans the figure, so it is not merged or grown.
    from_model: bool = False
    # IMAGE only: the caption printed next to the figure (its TEXT region stays too).
    caption: str = ""
    # TEXT only: a heading line split off the paragraph it was set on.
    heading: bool = False
    # TABLE only: read by the order of evidence (PDF_TABLE_EXTRACTION=evidence); its caption stays outside the grid.
    from_evidence: bool = False
    # TABLE only: the grid-quality score Q of the grid when read by the order of evidence (None otherwise).
    table_q: float | None = None
    # TABLE only, shadow mode: the hybrid defect report of the emitted grid (table_hybrid.Report.log_fields()); never read by the emitters.
    table_hybrid: dict[str, Any] | None = None
    # TABLE only, hybrid mode: the grid is the table-structure model's, filled from the page's own words. It is never merged
    # with another region, never re-read from the page and never demoted to text (see table_hybrid_emit).
    from_model_grid: bool = False
    # TEXT only: read by OCR from the page image. Its box is the whole page, not where the text sits.
    from_ocr: bool = False


@dataclass
class ColumnDetectionResult:
    """Outcome of page-column detection.

    A non-``None`` ``gutter_x`` indicates the page was classified as
    two-column with the gutter at that x. ``confidence`` is a heuristic
    score in ``[0, 1]`` derived from voting strength, vertical
    distribution of supporting lines, and side-population balance.

    ``details`` carries diagnostic fields (vote counts, peak metrics,
    rejection reason) intended for debugging and tests; production code
    should not branch on its contents. The dataclass is the function's
    return type rather than a bare ``Optional[float]`` so callers can
    introspect confidence and rejection reasons without re-running the
    detector. Existing callers extract ``.gutter_x`` and keep
    behaviour identical.
    """
    gutter_x: Optional[float]
    confidence: float = 0.0
    details: Dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

_DPI = 150

# Pages rasterized per DocumentRasterCache window (~6 MB per letter page at _DPI).
_RASTER_WINDOW_PAGES = 16
# The layout model's input: 480-640 px, so 72 DPI suffices. Its pages are small
# (~1.5 MB each), so a wider window means fewer whole-document opens per render.
MODEL_DPI = 72
MODEL_RASTER_WINDOW_PAGES = 32
# Pages per layout-model call: a batch gives the same boxes for ~10% less CPU a
# page. A divisor of MODEL_RASTER_WINDOW_PAGES, so a batch stays in one window.
MODEL_BATCH_PAGES = 4

# A page carrying more vector primitives than this is a CAD/GIS drawing sheet
# rather than a document page, and has no document layout to recover: the
# union-find clustering in _segment_vector_blocks degrades toward O(n^2) there
# (1.5e9 pair tests on a 350k-primitive sheet, ~166 s) and the primitive dicts
# alone cost ~2 GB. Such pages are emitted as a single full-page IMAGE for the
# vision model instead. Ordinary figure-heavy pages carry a few thousand.
_MAX_VECTOR_PRIMITIVES = 50_000

_PRIORITY = {
    LayoutRegionType.IMAGE: 0,
    LayoutRegionType.TABLE: 1,
    LayoutRegionType.LIST: 2,
    LayoutRegionType.TEXT: 3,
}

_PROXIMITY_MERGE_GAP = 2.0

# Maximum bbox edge-to-edge distance (in PDF points) at which the
# same-column-side (gutter) constraint may be relaxed during merging.
# Relaxation applies only when one region is TABLE and the other is TEXT
# and their edge-to-edge gap is at most this value -- e.g. column body
# text whose bbox barely touches a wide table on the other side of the
# gutter. All other type pairs still require matching column side.
# Applies to ``_resolve_overlaps`` (overlap + proximity merging).
_GUTTER_RELAX_GAP = 2.0


def _gutter_relax_merge_pair(
    r: LayoutRegion,
    a: LayoutRegion,
    gap: Optional[float],
) -> bool:
    """True when a near-touching pair may ignore the column-side gate."""
    if gap is None or gap > _GUTTER_RELAX_GAP:
        return False
    types = {r.type, a.type}
    return (
        LayoutRegionType.TABLE in types
        and LayoutRegionType.TEXT in types
    )


# Maximum bbox area (PDF sq points) the non-TABLE side may have in order
# to be eligible for proximity merging with a TABLE region. Prevents a
# table from absorbing -- or being absorbed into -- a substantial
# neighbouring TEXT/IMAGE/LIST block whose bbox merely came within
# ``_PROXIMITY_MERGE_GAP`` of the table. Two near-touching tables, or
# two near-touching non-tables, are unaffected by this gate. Applies to
# the proximity branch of ``_resolve_overlaps``; the overlap branch
# applies the same area gate but only when the overlap is sub-threshold
# (see ``_TABLE_OVERLAP_MIN_CONTAINED`` /
# ``_table_overlap_with_large_neighbor_allowed``) so genuine duplicate
# detections (one region mostly inside the other) still merge.
_TABLE_PROXIMITY_NEIGHBOR_MAX_AREA = 2000.0


_TABLE_NUMBER_START = re.compile(r"^\s*(Table|Figure|TABLE|FIGURE)\s+[A-Z]?\d")


def _evidence_table_keeps_caption_out(r: LayoutRegion, a: LayoutRegion) -> bool:
    """A table read by the order of evidence never takes the text above or below it into its grid: a TEXT region that
    opens with a table or figure number, ends above the table's top or starts below its bottom stays a sibling (the
    legacy flow folds such a line into the header or the last row; the order of evidence reads the header itself and
    ends the grid where the table ends, and a merged region would be re-extracted without its evidence)."""
    table, other = (r, a) if r.type == LayoutRegionType.TABLE else (a, r)
    return (
        table.type == LayoutRegionType.TABLE and table.from_evidence
        and other.type == LayoutRegionType.TEXT
        and (bool(_TABLE_NUMBER_START.match(other.text or "")) or other.bbox[3] <= table.bbox[1] + 2.0
             or other.bbox[1] >= table.bbox[3] - 2.0)
    )


def _evidence_table_kept_apart(r: LayoutRegion, a: LayoutRegion) -> bool:
    """Two TABLE regions, one of them read by the order of evidence, are never merged: the union would be
    re-extracted as one grid and lose the evidence decision (``from_evidence``, ``table_q``) of the table that
    was accepted on its own. ``table_reconcile.apply`` already drops the legacy tables an evidence table overlaps,
    and the tables found later are built from words outside it, so the other table is a neighbour, not a copy."""
    return (
        r.type == LayoutRegionType.TABLE and a.type == LayoutRegionType.TABLE
        and (r.from_evidence or a.from_evidence)
    )


def _table_proximity_neighbor_allowed(
    r: LayoutRegion, a: LayoutRegion
) -> bool:
    """Gate proximity merges between TABLE and non-TABLE regions.

    Returns ``False`` only when exactly one of ``r``/``a`` is a TABLE and
    the other's bbox area exceeds ``_TABLE_PROXIMITY_NEIGHBOR_MAX_AREA``.
    All other pairings (table+table, non-table+non-table, or table+small
    non-table) return ``True`` and are unaffected by this gate.
    """
    r_is_table = r.type == LayoutRegionType.TABLE
    a_is_table = a.type == LayoutRegionType.TABLE
    if r_is_table == a_is_table:
        return True
    # Header-shape bypass: a short TEXT region flush against the top of
    # the table and horizontally contained within it folds in even when
    # its bbox area exceeds the neighbour cap.
    if _evidence_table_keeps_caption_out(r, a):
        return False
    if _text_is_table_top_header(r, a):
        return True
    non_table = a if r_is_table else r
    x0, y0, x1, y1 = non_table.bbox
    area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    return area <= _TABLE_PROXIMITY_NEIGHBOR_MAX_AREA


# Share of a substantial non-TABLE neighbour that must lie inside a TABLE
# for the overlap branch of ``_resolve_overlaps`` to merge them. Less is
# layout adjacency (body text whose bbox dips into the table), not a
# duplicate detection.
_TABLE_OVERLAP_MIN_CONTAINED = 0.5


def _table_overlap_with_large_neighbor_allowed(
    r: LayoutRegion, a: LayoutRegion
) -> bool:
    """Gate overlap-branch merges between a TABLE and a large non-TABLE
    neighbour.

    Returns ``False`` only when exactly one of ``r``/``a`` is a TABLE,
    the other's bbox area exceeds ``_TABLE_PROXIMITY_NEIGHBOR_MAX_AREA``,
    less than ``_TABLE_OVERLAP_MIN_CONTAINED`` of it lies inside the
    table, and the table is not enclosed by it. The regions are then kept
    as siblings.

    All other pairings (table+table, non-table+non-table, table+small
    non-table) and pairings with substantial mutual overlap return
    ``True`` and are unaffected by this gate. Mirrors the area-based
    rationale of ``_table_proximity_neighbor_allowed`` for the overlap
    branch.
    """
    r_is_table = r.type == LayoutRegionType.TABLE
    a_is_table = a.type == LayoutRegionType.TABLE
    if r_is_table == a_is_table:
        return True
    # Header-shape bypass: a short TEXT region flush against the top of
    # the table and horizontally contained within it folds in even when
    # its bbox area exceeds the neighbour cap and the overlap with the
    # table is sub-threshold -- which is precisely the situation a
    # missed multi-row column header produces (bbox-jitter overlap at
    # the table's top edge).
    if _evidence_table_keeps_caption_out(r, a):
        return False
    if _text_is_table_top_header(r, a):
        return True
    non_table = a if r_is_table else r
    nx0, ny0, nx1, ny1 = non_table.bbox
    area = max(0.0, nx1 - nx0) * max(0.0, ny1 - ny0)
    if area <= _TABLE_PROXIMITY_NEIGHBOR_MAX_AREA:
        return True
    table = r if r_is_table else a
    # The merge takes the union bbox, so a large block lying mostly outside
    # the table would stretch the table over it (and over whatever else the
    # union then overlaps). Merge only a duplicate (text mostly inside the
    # table) or a false table enclosed by text (see _table_contained_in_text).
    return (
        _overlap_ratio(non_table.bbox, table.bbox) >= _TABLE_OVERLAP_MIN_CONTAINED
        or _table_contained_in_text(table, non_table)
    )


# Share of a TEXT/LIST region's bbox that must lie inside an IMAGE for the
# image to absorb it. Text that only brushes an image's bbox (a paragraph
# beside a photo or a decorative corner graphic) stays a sibling.
_IMAGE_TEXT_CONTAINMENT_RATIO = 0.5
_TABLE_IN_IMAGE_CONTAINMENT_RATIO = 0.9


def _image_text_merge_allowed(r: LayoutRegion, a: LayoutRegion) -> bool:
    """Gate merges between an IMAGE and a TEXT/LIST/TABLE region.

    An IMAGE block carries only pixels, so anything folded into it is lost
    from the output. Only label-sized text lying mostly inside the image
    (in-figure annotations, chart labels) may merge, and a TABLE only when
    it sits almost wholly inside (a false grid detected on chart gridlines).
    """
    if r.type == LayoutRegionType.IMAGE and a.type != LayoutRegionType.IMAGE:
        image, text = r, a
    elif a.type == LayoutRegionType.IMAGE and r.type != LayoutRegionType.IMAGE:
        image, text = a, r
    else:
        return not (r.type == LayoutRegionType.IMAGE and (r.from_model or a.from_model))
    if text.type == LayoutRegionType.TABLE:
        return _overlap_ratio(text.bbox, image.bbox) >= _TABLE_IN_IMAGE_CONTAINMENT_RATIO
    if len((text.text or "").split()) > _IMAGE_LABEL_MAX_WORDS:
        return False
    return _overlap_ratio(text.bbox, image.bbox) >= _IMAGE_TEXT_CONTAINMENT_RATIO


# Minimum fraction of a TABLE that must lie inside a TEXT region for the
# normal type-priority (TABLE > TEXT) to be inverted during overlap
# merging. When this threshold is met, the TABLE is treated as a false
# positive sitting inside a larger text block: the TEXT region becomes
# the merge primary, the merged result is TEXT-typed, and the table_grid
# is discarded. Set generously (0.9) so bbox jitter / small overhangs do
# not prevent the inversion, while partial overlaps that represent real
# layout adjacency (table next to body text) still take the normal path.
# Applies only to the overlap branch of ``_resolve_overlaps``; proximity
# merges never satisfy a containment ratio by construction.
_TABLE_IN_TEXT_CONTAINMENT_RATIO = 0.9


def _table_contained_in_text(
    table: LayoutRegion, text: LayoutRegion
) -> bool:
    """True when ``table`` is mostly enclosed by ``text``.

    Returns ``False`` for any pairing other than (TABLE, TEXT). When
    ``True``, ``_resolve_overlaps`` flips the merge primary so the
    output region carries TEXT semantics rather than absorbing the text
    into the table.
    """
    if (table.type != LayoutRegionType.TABLE
            or text.type != LayoutRegionType.TEXT):
        return False
    return (
        _overlap_ratio(table.bbox, text.bbox)
        >= _TABLE_IN_TEXT_CONTAINMENT_RATIO
    )


# Header-attach relaxation: parameters identifying a TEXT region that
# sits flush against the top of a TABLE and is shaped like a missed
# column header (e.g. group/period bands such as "Three Months Ended
# October 31," that span multiple data-row columns and therefore aren't
# picked up by pdfplumber's grid detection). Such regions should fold
# back into the table even though the area-based gates would otherwise
# reject the merge: the header's bbox area typically exceeds
# ``_TABLE_PROXIMITY_NEIGHBOR_MAX_AREA`` while its overlap with the
# table is only bbox-jitter (sub ``_TABLE_OVERLAP_MIN_CONTAINED``).
#
# The relaxation is intentionally narrow -- it bypasses only the
# area+overlap gates, only for (TABLE, TEXT) pairs, and only when the
# text region looks geometrically like an attached header (above, flush,
# horizontally contained, short). Titles separated from the table by
# meaningful whitespace, footnotes/legends below the table, paragraphs
# wider than the table, and tall multi-line bodies are all rejected by
# at least one of the four geometric conditions.
#
# Vertical: |table.y0 - text.y1| <= TOLERANCE captures both tiny
# bbox-jitter overlaps (text bottom just past table top) and gap touches
# within proximity. Set to a few points so a header band visually
# touching the table top edge is admitted, while a section title
# separated by even modest whitespace (~5pt+) is not.
_HEADER_ATTACH_VERTICAL_TOLERANCE = 4.0
# Horizontal: the text x-range must be inside the table x-range within
# this margin. Wider-than-table text is a paragraph/caption, not a
# header.
_HEADER_ATTACH_X_MARGIN = 2.0
# Height cap: a few lines of typical 9-10pt body text. Taller blocks
# (titles + subtitles, paragraphs) are excluded even if they happen to
# sit flush against the table.
_HEADER_ATTACH_MAX_HEIGHT = 40.0


def _text_is_table_top_header(
    r: LayoutRegion, a: LayoutRegion
) -> bool:
    """True when one of ``r`` / ``a`` is a TEXT region sitting flush
    against the top of the other's TABLE bbox and shaped like a column
    header.

    Used as a bypass inside the area-based gates
    (``_table_proximity_neighbor_allowed`` and
    ``_table_overlap_with_large_neighbor_allowed``) so that genuine
    column headers split off by detection -- e.g. group/period bands on
    financial statements that don't align with the data-row column grid
    -- are folded back into the table even when the header's bbox area
    exceeds ``_TABLE_PROXIMITY_NEIGHBOR_MAX_AREA``.

    Returns ``False`` for any pairing other than (TABLE, TEXT), for TEXT
    regions sitting below or beside the table (footnote / legend
    territory), for TEXT regions whose x-range escapes the table
    horizontally (paragraph or full-width caption), and for tall TEXT
    regions (multi-line body / stacked title).
    """
    if r.type == LayoutRegionType.TABLE and a.type == LayoutRegionType.TEXT:
        table, text = r, a
    elif a.type == LayoutRegionType.TABLE and r.type == LayoutRegionType.TEXT:
        table, text = a, r
    else:
        return False
    tx0, ty0, tx1, ty1 = text.bbox
    bx0, by0, bx1, by1 = table.bbox
    # Must originate above the table top -- excludes footnotes / legends
    # whose bbox happens to nick the table at the bottom edge.
    if ty0 >= by0:
        return False
    # Text bottom must lie within bbox-jitter distance of the table's
    # top edge. Handles both small overlaps (text.y1 slightly past
    # table.y0) and small gaps (text.y1 just short of table.y0).
    if abs(by0 - ty1) > _HEADER_ATTACH_VERTICAL_TOLERANCE:
        return False
    # x-range must be contained in the table's x-range. Wider text is
    # a paragraph above the table, not a column header.
    if tx0 < bx0 - _HEADER_ATTACH_X_MARGIN:
        return False
    if tx1 > bx1 + _HEADER_ATTACH_X_MARGIN:
        return False
    # Short height only -- multi-row headers up to ~3-4 lines are
    # accepted; taller blocks are body text or stacked titles.
    if (ty1 - ty0) > _HEADER_ATTACH_MAX_HEIGHT:
        return False
    return True


# A TEXT region with fewer than this many whitespace-separated tokens is
# eligible to be absorbed into a closer adjacent TEXT region in reading
# order. Tune via the ``max_small_words`` parameter of
# ``_merge_small_text_regions`` if a different policy is needed per page.
_SMALL_TEXT_WORD_THRESHOLD = 5

# Maximum bbox edge-to-edge distance (in PDF points) at which a small
# TEXT region is allowed to merge with a neighbor. Beyond this, the
# small region is left as its own block even if it has no closer
# TEXT neighbor. Set to ``None`` (or pass ``max_gap=None``) to disable
# the cap entirely.
_SMALL_TEXT_MAX_MERGE_GAP: Optional[float] = 20.0


# --------------------------------------------------------------------------- #
# Column-detection configuration
#
# All tunables for ``_detect_page_columns`` live here so that the
# algorithm's policy choices stay separable from its mechanics. Each
# value was picked to reject realistic false positives (table rows
# without an enclosing table bbox, sidebars, short notes) while still
# accepting genuine two-column body text on typical academic/letter
# layouts. Where a constant is paired with a second one (e.g. min/max
# gutter width), both are listed together.
# --------------------------------------------------------------------------- #

# Minimum number of valid words on a page below which column detection
# is skipped entirely. The statistical signals (peak voting, y-spread,
# side balance) become too noisy on near-empty pages.
_COL_MIN_WORDS = 20

# Minimum number of *middle-spanning* raw lines required before any
# voting tally is even considered. Spanning lines are those that extend
# horizontally to both sides of the page midpoint -- only they can host
# a candidate gutter. Below this many spanners, a peak can be assembled
# by accident.
_COL_MIN_SPANNING_LINES = 5

# Number of significant internal gaps a single line may have before it
# is classified as a tabular row and excluded from voting. Prose lines
# essentially never carry 3+ large internal gaps; rows of a table
# almost always do.
_COL_TABULAR_GAP_COUNT = 3

# Threshold (PDF points) above which an internal line gap is counted
# as "significant" for tabular-row self-detection. Slightly above the
# floor used for gutter candidates because justified prose can yield
# 6-8 pt intra-line gaps that should not count as tabular structure.
_COL_TABULAR_MIN_GAP = 8.0

# Bin size (PDF points) for the gap-position coverage histogram.
_COL_BIN_SIZE = 4.0

# Min/max gap width (PDF points) for a line gap to be a plausible
# gutter candidate. Below the min, the "gap" is intra-line whitespace;
# above the max, it is blank-space layout rather than a true gutter.
#
# Tuned to 8.0 (matching ``_COL_TABULAR_MIN_GAP``) after observing that
# typesetters routinely produce inter-column gutters in the 9-10 pt
# range on academic two-column layouts. The previous 10.0 floor
# rejected gutters that came in fractionally narrow (e.g. 9.96 pt on
# justified two-column body text) and cascaded into a single-region
# page. The tabular-row defense at line level (``_is_tabular_row``,
# 3+ significant gaps) is unaffected -- it counts gaps, not their
# width.
_COL_MIN_GUTTER_WIDTH = 8.0
_COL_MAX_GUTTER_WIDTH = 80.0

# Allowed central x-range of the page for a candidate gutter midpoint,
# expressed as fractions of page width. Slightly wider than the
# previous 0.25-0.75 to accommodate asymmetric two-column layouts
# (e.g. wider main column with a narrower secondary column).
_COL_CENTRAL_RANGE = (0.20, 0.80)

# Fraction of the peak voter count that adjacent bins must reach to
# join the peak plateau. Used to identify "peak supporters" (voters
# whose vote landed in the plateau) for the y-distribution signal in
# Stage 6. No longer used to estimate the gutter's width or centre --
# see ``_COL_PEAK_CORE_FRACTION``.
_COL_PLATEAU_FRACTION = 0.70

# Fraction of the peak voter count that adjacent bins must reach to
# count as part of the peak's "sharp core". Used to estimate the
# gutter's width and centre in Stage 5.
#
# Rationale: a line's vote in Stage 4 is cast on every bin its gap
# spans, so a line with a wide central gap (e.g. a short code line
# in the left column paired with prose in the right) drags the 70 %
# plateau far beyond the true gutter -- even when every spanning
# line agrees on where the gutter sits. The 70 % plateau therefore
# conflates "diffuse / multi-peak histogram" (legitimate reject)
# with "sharp peak whose shoulders are inflated by wide-gap voting"
# (false reject). A higher fraction isolates the sharp core where
# coverage is essentially at the peak, giving a width measure that
# is robust to vote-spreading and a centre that lands on the true
# gutter rather than the midpoint of the inflated plateau.
#
# Tuned to 0.95 to allow 1-bin off-by-one tolerance at typical peak
# magnitudes (~30-40 voters) while still rejecting genuinely flat
# ridges. For small peaks the off-by-one floor ``peak - 1`` may bind
# instead; see the ``min(peak - 1, _COL_PEAK_CORE_FRACTION * peak)``
# threshold in Stage 5.
_COL_PEAK_CORE_FRACTION = 0.95

# Absolute floor on the peak voter count and on the peak/spanner
# ratio. Both must be cleared.
_COL_MIN_PEAK_VOTES = 5
_COL_MIN_PEAK_RATIO = 0.40

# Voting-word fraction: among lines that span the *candidate* gutter
# (computed in Stage 6 after the gutter is discovered), what share of
# their words sit in lines that actually voted for a gap there. This is
# the primary defense against the "undetected table rows synthesize a
# gutter" failure mode. A real two-column body has every gutter-spanning
# line voting (fraction = 1.0). A table band has only the table rows
# voting; body rows from outside the table that span past the candidate
# gutter contribute words to the denominator but no vote, so the
# fraction drops well below this floor.
#
# Earlier revisions computed the fraction against lines spanning the
# page midpoint instead of the candidate gutter. That broke on
# asymmetric layouts where one column is wider than half the page
# (e.g. resumes with a wide left column and narrow sidebar): pure
# left-column lines whose words extended just past mid_page padded
# the denominator without voting, pulling the fraction below 0.80
# even when every line that genuinely spans the gutter voted.
#
# Tuned to 0.80 so a 40-row table over a tiny body still rejects.
_COL_MIN_VOTING_WORD_FRACTION = 0.80

# voter_text_coverage, side_balance, and n_thirds are recorded for
# diagnostics and contribute (only) softly to the confidence score.
# They are NOT hard rejects: each one fails on legitimate two-column
# pages where one column ends earlier than the other (e.g.
# references on the right are shorter than body on the left -- the
# academic-paper-final-page pattern). Earlier revisions tried them
# as hard gates and rejected valid asymmetric layouts. The
# voting_word_fraction check above distinguishes real gutters from
# table bands without depending on column-height symmetry.

# Lower bound on the combined confidence score below which the
# detection is reported as ``None``. The score itself is still
# returned in the result for diagnostics.
_COL_MIN_CONFIDENCE = 0.50

# --------------------------------------------------------------------------- #
# Projection-based rescue configuration
#
# When ``_detect_page_columns`` is about to hard-reject a candidate
# gutter (voting_word_fraction or confidence gate), a vertical
# ink-projection profile on the rasterized page can rescue it if the
# candidate sits in a clear, low-ink valley. This catches cases where
# the text-side signal is weakened by extraction quirks (justified
# spacing, narrow gutters) but the page is visually unambiguous.
#
# Rescue runs only when:
#   * a ``raster_getter`` callable is provided by the caller,
#   * a candidate ``gutter_x`` was discovered (Stage 5 succeeded),
#   * ``confidence >= _COL_RESCUE_MIN_CONFIDENCE`` -- we don't try to
#     rescue candidates that the text-side signal already considers
#     near-garbage.
#
# All three projection thresholds below are conservative: they let
# through clear visual gutters and reject everything else. They are
# not a substitute for the text-side checks; rescue tightens the
# accept set, it never widens it past what a clear projection shows.
# --------------------------------------------------------------------------- #

# Minimum text-side confidence at which a hard-rejected candidate is
# eligible for projection rescue. Below this the text-side signal is
# too weak to trust the candidate gutter position in the first place.
_COL_RESCUE_MIN_CONFIDENCE = 0.60

# Maximum ratio of (smoothed ink at the candidate gutter) to
# (reference column ink) for the rescue to accept. A typical
# two-column body has a near-zero-ink gutter against text columns
# carrying 50-200 px of ink per column at 150 DPI, so the ratio at a
# real gutter is usually well below 0.05. The 0.10 cap leaves headroom
# for the occasional cross-gutter heading or rule that puts a small
# amount of ink in the gutter band.
_COL_RESCUE_INK_RATIO = 0.10

# Absolute floor on the reference column ink (in pixels, post-smoothing)
# below which the projection signal is considered unreliable. A
# near-empty page can have a "zero-ink gutter" against equally-zero
# columns, which is meaningless. Tuned for 150 DPI; if ``_DPI`` is
# changed substantially this should be scaled in proportion.
_COL_RESCUE_MIN_REFERENCE_INK = 20.0


_LIST_PATTERN = re.compile(
    r'^\s*(?:'
    r'[\u2022\-\*\u2013\u2014\u2023\u2043\u2217\u25aa\u25cf\u25a0\u25c6\u25ba\u2192\u00b7]'
    r'|\(\s*cid\s*:\s*\d+\s*\)'
    r'|\(\s*\d+\s*\)|\d+[.)]'
    r'|\(\s*[a-zA-Z]\s*\)|[a-zA-Z][.)]'
    r'|[ivxlcdmIVXLCDM]+[.)]'
    r')\s+'
)


def _validate_gutter_with_projection(
    raster_getter: Callable[[], Tuple[np.ndarray, float]],
    gutter_x_pts: float,
    gutter_width_pts: float,
    page_w: float,
) -> Dict[str, Any]:
    """Validate a candidate gutter via vertical ink-projection profile.

    Returns a diagnostics dict. ``accepted`` is True when the smoothed
    ink at the candidate gutter drops to at most
    ``_COL_RESCUE_INK_RATIO`` of the reference column ink (median
    column ink in the central 20-80% band, excluding the candidate
    window itself).

    This is the rescue path for candidates the text-side detector
    would otherwise hard-reject; see ``_COL_RESCUE_*`` for tunables.
    The function never raises -- raster or threshold failures return
    ``accepted=False`` with a reason. Caller is responsible for only
    invoking this when ``raster_getter`` is non-None.
    """
    try:
        img_rgb, scale = raster_getter()
    except Exception as e:  # pragma: no cover -- defensive
        return {"accepted": False, "reason": f"raster failed: {e!r}"}
    if img_rgb is None or img_rgb.size == 0:
        return {"accepted": False, "reason": "raster empty"}

    bw = _binarize_foreground(img_rgb)
    H, W = bw.shape
    if W < 10 or H < 10:
        return {"accepted": False, "reason": "raster too small"}

    # Vertical projection: count foreground pixels per column.
    col_ink = (bw > 0).sum(axis=0).astype(np.float64)
    # Light box smoothing suppresses 1-2 px kerning jitter without
    # widening the gutter valley enough to mask a real narrow gutter.
    kernel_n = 5
    kernel = np.ones(kernel_n) / float(kernel_n)
    col_smooth = np.convolve(col_ink, kernel, mode="same")

    gutter_x_px = int(round(gutter_x_pts * scale))
    if gutter_x_px < 0 or gutter_x_px >= W:
        return {"accepted": False, "reason": "gutter x outside raster"}

    # Test window centered on the candidate, sized to half the
    # estimated gutter width on each side. The minimum within this
    # window is what the projection considers the "gutter floor"; the
    # candidate gutter doesn't have to land exactly on the global
    # argmin, just inside a sufficiently low patch.
    half_gw_px = max(2, int(round((gutter_width_pts / 2.0) * scale)))
    lo = max(0, gutter_x_px - half_gw_px)
    hi = min(W, gutter_x_px + half_gw_px + 1)
    if hi - lo < 3:
        return {"accepted": False, "reason": "gutter window too narrow"}
    min_in_window = float(col_smooth[lo:hi].min())

    # Reference ink: median of column ink in the central 20-80% band,
    # excluding the test window. Median is robust to outliers (a
    # single super-dense column from descender alignment, a vertical
    # rule, etc.) and to the gutter valley itself sneaking into the
    # pool. The central band excludes the page margins, which would
    # otherwise drag the median down toward zero.
    central_lo = int(0.20 * W)
    central_hi = int(0.80 * W)
    mask = np.zeros(W, dtype=bool)
    mask[central_lo:central_hi] = True
    mask[lo:hi] = False
    pool = col_smooth[mask]
    if pool.size == 0:
        return {"accepted": False, "reason": "no reference columns"}
    reference_ink = float(np.median(pool))

    if reference_ink < _COL_RESCUE_MIN_REFERENCE_INK:
        return {
            "accepted": False,
            "reason": "page too sparse to trust projection",
            "reference_ink": reference_ink,
            "min_ink_in_window": min_in_window,
        }

    ratio = min_in_window / reference_ink
    accepted = ratio <= _COL_RESCUE_INK_RATIO

    return {
        "accepted": accepted,
        "min_ink_in_window": min_in_window,
        "reference_ink": reference_ink,
        "ink_ratio": ratio,
        "ink_ratio_threshold": _COL_RESCUE_INK_RATIO,
        "gutter_x_px": gutter_x_px,
        "window_px": (lo, hi),
    }


def _detect_page_columns(
    all_words: List[Dict[str, Any]],
    page_w: float,
    page_h: float,
    table_bboxes: Optional[List[Tuple[float, float, float, float]]] = None,
    raster_getter: Optional[Callable[[], Tuple[np.ndarray, float]]] = None,
) -> ColumnDetectionResult:
    """Detect a two-column page gutter, with confidence and diagnostics.

    Returns a :class:`ColumnDetectionResult`. When the page is judged
    single-column, ``gutter_x`` is ``None``; otherwise it carries the
    x-coordinate of the gutter midpoint.

    ``table_bboxes`` (optional): bboxes of regions already known to be
    tables. Lines whose words lie mostly inside one of these bboxes are
    excluded from voting -- their gap pattern is driven by table column
    structure, not page column flow. Critically, this only suppresses
    rows of tables that upstream detection actually found. Rows of
    *undetected* tables are filtered by an independent
    in-function heuristic (see ``_is_tabular_row`` below).

    ``raster_getter`` (optional): a zero-arg callable returning
    ``(img_rgb, scale_px_per_pt)``. When provided, a candidate that
    would otherwise be hard-rejected at the ``voting_word_fraction``
    or ``confidence`` gate may be rescued if a vertical ink-projection
    profile shows a clear valley at the candidate gutter. Rescue is
    capped by ``_COL_RESCUE_MIN_CONFIDENCE`` so it never rescues
    candidates the text-side already considered weak. When omitted
    behavior is identical to the pre-rescue version.

    The detector defends against three classes of false positive:

    1. *Undetected table rows* -- caught by self-detecting tabular
       lines (3+ significant internal gaps) and by the y-distribution
       check on peak supporters (table rows cluster in a narrow band).
    2. *Sidebars and narrow note columns* -- caught by the
       side-population balance check.
    3. *Chance central-gap alignment on single-column pages* -- caught
       by a higher floor on peak voter count and peak/spanner ratio,
       plus the y-distribution and balance checks above.

    Tunables live as module constants prefixed ``_COL_``.
    """
    # ----- Stage 0: trivial rejects -----
    if not all_words or page_w < 100.0 or page_h < 100.0:
        return ColumnDetectionResult(
            None, 0.0, {"reason": "page too small or empty"}
        )

    # ----- Stage 1: filter to usable words -----
    real_words: List[Dict[str, Any]] = []
    for w in all_words:
        if str(w.get("fontname", "")) == "_synthetic_bullet":
            continue
        try:
            float(w["x0"]); float(w["x1"])
            float(w["top"]); float(w["bottom"])
        except (KeyError, ValueError, TypeError):
            continue
        real_words.append(w)
    if len(real_words) < _COL_MIN_WORDS:
        return ColumnDetectionResult(
            None, 0.0,
            {"reason": "too few valid words", "n_words": len(real_words)},
        )

    tbs = list(table_bboxes or [])

    # ----- Stage 2: group words into raw lines by y-overlap -----
    # No horizontal split here -- cross-gutter words on the same y must
    # fuse so we can observe the gap. (Identical to the previous
    # implementation; preserved verbatim.)
    ws = sorted(real_words, key=lambda w: (float(w["top"]), float(w["x0"])))
    raw_lines: List[List[Dict[str, Any]]] = [[ws[0]]]
    for w in ws[1:]:
        prev = raw_lines[-1][-1]
        prev_cy = (float(prev["top"]) + float(prev["bottom"])) / 2.0
        cur_cy = (float(w["top"]) + float(w["bottom"])) / 2.0
        ref_h = min(
            float(prev["bottom"]) - float(prev["top"]),
            float(w["bottom"]) - float(w["top"]),
        )
        ref_h = ref_h if ref_h > 0 else 1.0
        if abs(cur_cy - prev_cy) < 0.5 * ref_h:
            raw_lines[-1].append(w)
        else:
            raw_lines.append([w])

    # ----- Stage 3: per-line helpers -----

    def _line_inside_table(line: List[Dict[str, Any]]) -> bool:
        # Majority-of-word-centroids test against each table bbox.
        # "Majority" (not "all") because pdfplumber sometimes clips a
        # table's bbox tightly around its rules and excludes the
        # header row's text.
        if not tbs:
            return False
        for tx0, ty0, tx1, ty1 in tbs:
            n_in = 0
            for w in line:
                try:
                    cx = (float(w["x0"]) + float(w["x1"])) / 2.0
                    cy = (float(w["top"]) + float(w["bottom"])) / 2.0
                except (KeyError, ValueError, TypeError):
                    continue
                if tx0 <= cx <= tx1 and ty0 <= cy <= ty1:
                    n_in += 1
            if n_in > len(line) / 2:
                return True
        return False

    def _significant_gaps(
        line_sorted: List[Dict[str, Any]],
    ) -> List[Tuple[float, float]]:
        """Return ``(x_left, x_right)`` for each gap >= the tabular
        threshold. Sorted by x. Caller pre-sorts ``line_sorted``."""
        gaps: List[Tuple[float, float]] = []
        for i in range(len(line_sorted) - 1):
            x_a = float(line_sorted[i]["x1"])
            x_b = float(line_sorted[i + 1]["x0"])
            if x_b - x_a >= _COL_TABULAR_MIN_GAP:
                gaps.append((x_a, x_b))
        return gaps

    def _is_tabular_row(sig_gaps: List[Tuple[float, float]]) -> bool:
        # 3+ significant gaps is the signature of a table row. Heading
        # lines like "Title         Page" carry one big gap; running
        # heads like "Section     Title     Page" carry two and remain
        # ambiguous (we let those vote, since y-distribution and side
        # balance will filter chance peaks). Three or more is the
        # decisive cutoff.
        return len(sig_gaps) >= _COL_TABULAR_GAP_COUNT

    # ----- Stage 4: vote on candidate gutter x-positions -----
    bin_size = _COL_BIN_SIZE
    n_bins = max(2, int(np.ceil(page_w / bin_size)))
    coverage = np.zeros(n_bins, dtype=np.float64)
    mid_page = page_w * 0.5
    central_lo = _COL_CENTRAL_RANGE[0] * page_w
    central_hi = _COL_CENTRAL_RANGE[1] * page_w

    n_spanning = 0
    n_excluded_table_bbox = 0
    n_excluded_tabular = 0
    # Word-count bookkeeping for the voting_word_fraction check
    # (Stage 7). A table row contributes few words; a body row in a
    # 2-col layout contributes many. Comparing word counts catches
    # narrow-table false positives that line counts alone miss.
    n_voting_words = 0
    n_spanning_words = 0
    # voters: each is (bin_lo, bin_hi_exclusive, line_y_center) so we
    # can later identify which lines voted for the eventual peak and
    # examine their vertical distribution.
    voters: List[Tuple[int, int, float]] = []

    for line in raw_lines:
        if len(line) < 2:
            continue
        line_sorted = sorted(line, key=lambda w: float(w["x0"]))
        min_x = float(line_sorted[0]["x0"])
        max_x = float(line_sorted[-1]["x1"])
        # Must straddle the middle to plausibly contain a gutter.
        if min_x >= mid_page or max_x <= mid_page:
            continue

        # Filter known table rows first (cheap, deterministic).
        if _line_inside_table(line):
            n_excluded_table_bbox += 1
            continue

        # Then self-detected table rows. We compute the significant-gap
        # list once and reuse it to pick the candidate gutter gap.
        sig_gaps = _significant_gaps(line_sorted)
        if _is_tabular_row(sig_gaps):
            n_excluded_tabular += 1
            continue

        n_spanning += 1
        n_spanning_words += len(line_sorted)

        # Pick the largest gap whose midpoint falls in the central
        # x-range. Restricting to significant gaps (>= _COL_TABULAR_MIN_GAP)
        # rules out routine inter-word whitespace; we still re-check
        # against _COL_MIN_GUTTER_WIDTH because the gutter width floor
        # is a separate, slightly larger policy.
        best_gap = 0.0
        best_xs: Optional[Tuple[float, float]] = None
        for x_a, x_b in sig_gaps:
            mid_g = (x_a + x_b) / 2.0
            if mid_g < central_lo or mid_g > central_hi:
                continue
            gap = x_b - x_a
            if gap > best_gap:
                best_gap = gap
                best_xs = (x_a, x_b)
        if best_xs is None or best_gap < _COL_MIN_GUTTER_WIDTH:
            continue

        b0 = max(0, int(best_xs[0] / bin_size))
        b1 = min(n_bins, int(np.ceil(best_xs[1] / bin_size)))
        if b1 <= b0:
            continue
        for b in range(b0, b1):
            coverage[b] += 1.0
        line_y = (
            float(line_sorted[0]["top"]) + float(line_sorted[0]["bottom"])
        ) / 2.0
        voters.append((b0, b1, line_y))
        n_voting_words += len(line_sorted)

    base_details: Dict[str, Any] = {
        "n_spanning": n_spanning,
        "n_excluded_table_bbox": n_excluded_table_bbox,
        "n_excluded_tabular": n_excluded_tabular,
        "n_voters": len(voters),
        "n_voting_words": n_voting_words,
        "n_spanning_words": n_spanning_words,
    }

    if n_spanning < _COL_MIN_SPANNING_LINES:
        return ColumnDetectionResult(
            None, 0.0,
            {**base_details, "reason": "too few middle-spanning lines"},
        )

    # ----- Stage 5: locate plateau (for Stage 6 supporters) and peak core -----
    peak = float(coverage.max())
    if peak < _COL_MIN_PEAK_VOTES or peak < _COL_MIN_PEAK_RATIO * n_spanning:
        return ColumnDetectionResult(
            None, 0.0,
            {**base_details, "peak": peak,
             "reason": "peak below absolute or ratio floor"},
        )

    # The 70 % plateau is no longer used to estimate the gutter's
    # width or centre (see ``_COL_PEAK_CORE_FRACTION`` and the peak-core
    # block below). It is still computed because Stage 6 uses
    # ``[best_a, best_b]`` to identify "peak supporters" -- voters
    # whose vote landed anywhere in the plateau -- when measuring the
    # y-distribution of the consensus.
    threshold = _COL_PLATEAU_FRACTION * peak
    best_a = best_b = -1
    best_width = 0
    i = 0
    while i < n_bins:
        if coverage[i] >= threshold:
            j = i
            while j < n_bins and coverage[j] >= threshold:
                j += 1
            width = j - i
            if width > best_width:
                best_width = width
                best_a = i
                best_b = j - 1
            i = j + 1
        else:
            i += 1

    if best_a < 0:
        return ColumnDetectionResult(
            None, 0.0,
            {**base_details, "peak": peak, "reason": "no plateau found"},
        )

    # Measure the gutter from the *sharp core* of the peak rather than
    # the 70 % plateau. Each line in Stage 4 casts its vote on every
    # bin its gap spans, so lines with wide central gaps (short
    # left-column code lines paired with full-width right-column
    # prose, page-wide headers, etc.) drag the 70 % shoulders well
    # beyond the true gutter even when every line agrees on the
    # gutter's location. The peak core -- bins at or essentially at
    # the peak value -- is robust to that spreading and locates the
    # gutter precisely. Anchored at the leftmost bin attaining the
    # peak and expanded contiguously in both directions while
    # coverage stays within tolerance of the peak.
    core_threshold = min(peak - 1.0, _COL_PEAK_CORE_FRACTION * peak)
    peak_bin = int(np.argmax(coverage))
    core_lo = peak_bin
    while core_lo > 0 and coverage[core_lo - 1] >= core_threshold:
        core_lo -= 1
    core_hi = peak_bin
    while core_hi < n_bins - 1 and coverage[core_hi + 1] >= core_threshold:
        core_hi += 1

    gutter_width = (core_hi - core_lo + 1) * bin_size
    if gutter_width < _COL_MIN_GUTTER_WIDTH:
        return ColumnDetectionResult(
            None, 0.0,
            {**base_details, "peak": peak, "gutter_width": gutter_width,
             "reason": "peak core narrower than min gutter width"},
        )
    if gutter_width > _COL_MAX_GUTTER_WIDTH:
        return ColumnDetectionResult(
            None, 0.0,
            {**base_details, "peak": peak, "gutter_width": gutter_width,
             "reason": "peak core wider than max gutter width"},
        )

    gutter_x = (core_lo + core_hi + 1) / 2.0 * bin_size
    if gutter_x <= 0.0 or gutter_x >= page_w:
        return ColumnDetectionResult(
            None, 0.0,
            {**base_details, "reason": "gutter x out of page bounds"},
        )

    # ----- Stage 6: validate the candidate -----
    # Peak supporters: voters whose bin range overlaps [best_a, best_b].
    peak_voter_ys = [
        vy for (vb0, vb1, vy) in voters
        if vb0 <= best_b and vb1 > best_a
    ]
    n_peak_voters = len(peak_voter_ys)

    # Vertical extent of the page's text body. The right denominator
    # for "do voters cover most of the body?" is the y-extent of all
    # valid words, not page_h: a page can have large image/whitespace
    # margins, and we'd otherwise wrongly demand voters span those.
    word_ys = [
        (float(w["top"]) + float(w["bottom"])) / 2.0 for w in real_words
    ]
    text_y_min = min(word_ys)
    text_y_max = max(word_ys)
    text_y_span = max(text_y_max - text_y_min, 1.0)

    if n_peak_voters >= 2:
        y_min = min(peak_voter_ys)
        y_max = max(peak_voter_ys)
        voter_y_span = y_max - y_min
    else:
        voter_y_span = 0.0
    voter_text_coverage = voter_y_span / text_y_span

    third_h = page_h / 3.0
    thirds_with_votes = set()
    for vy in peak_voter_ys:
        thirds_with_votes.add(min(2, max(0, int(vy / third_h))))
    n_thirds = len(thirds_with_votes)

    # Side-population balance among single-side lines. A "single-side
    # line" is one whose word centroids all fall on the same side of
    # the candidate gutter. Tidy two-column layouts produce few of
    # these (because every line has content in both columns), so we
    # skip the balance check entirely when neither side has enough
    # samples to give a stable ratio.
    n_left_only = 0
    n_right_only = 0
    for line in raw_lines:
        if not line:
            continue
        if _line_inside_table(line):
            continue
        n_left_words = 0
        n_right_words = 0
        for w in line:
            cx = _word_center_x(w)
            if cx is None:
                continue
            if cx < gutter_x:
                n_left_words += 1
            else:
                n_right_words += 1
        if n_left_words > 0 and n_right_words == 0:
            n_left_only += 1
        elif n_right_words > 0 and n_left_words == 0:
            n_right_only += 1

    max_side = max(n_left_only, n_right_only)
    min_side = min(n_left_only, n_right_only)
    side_balance = (min_side / max_side) if max_side > 0 else 0.0

    # Recompute the voting-word fraction against the *discovered* gutter
    # rather than the page midpoint. Stage 4 used ``mid_page`` as a
    # conservative proxy for "where might a gutter sit?" before we knew
    # the answer; once we've picked a candidate, lines whose content
    # never reaches it aren't relevant to whether a gutter exists there.
    #
    # The asymmetric-layout failure this addresses: when one column is
    # wider than half the page (e.g. a resume with a wide left column
    # and a narrow sidebar), pure left-column body lines whose words
    # extend just past ``mid_page`` are flagged as spanning by Stage 4
    # but cannot possibly host a gap at ``gutter_x``. They padded the
    # old denominator (``n_spanning_words``) without padding the
    # numerator, pulling the fraction below the 0.80 floor.
    #
    # Numerator and denominator are accumulated together so the
    # numerator is by construction a subset of the denominator
    # (fraction stays in [0, 1]). The table-band defense is preserved:
    # in that false-positive scenario the candidate gutter lands on a
    # table column, and single-column body lines that genuinely cross
    # it still lack any central gap, dragging the fraction down exactly
    # as before.
    gutter_span_margin = _COL_MIN_GUTTER_WIDTH / 2.0
    n_gutter_spanner_words = 0
    n_gutter_voter_words = 0
    for line in raw_lines:
        if len(line) < 2:
            continue
        line_sorted = sorted(line, key=lambda w: float(w["x0"]))
        min_x = float(line_sorted[0]["x0"])
        max_x = float(line_sorted[-1]["x1"])

        # Mirror Stage 4 exclusions so the denominator's universe
        # matches the original voter universe minus the
        # mid_page-only "false spanners".
        if _line_inside_table(line):
            continue
        sig_gaps = _significant_gaps(line_sorted)
        if _is_tabular_row(sig_gaps):
            continue

        # Span the actual gutter, not page mid. The margin ensures
        # a line barely touching one side of the gutter doesn't
        # qualify; it tolerates sub-bin alignment jitter.
        if not (
            min_x < gutter_x - gutter_span_margin
            and max_x > gutter_x + gutter_span_margin
        ):
            continue

        n_words = len(line_sorted)
        n_gutter_spanner_words += n_words

        # Replicate the Stage 4 voting test: a significant gap in
        # the central x-range, at least _COL_MIN_GUTTER_WIDTH wide.
        # ``break`` on first hit -- one qualifying gap is enough.
        for x_a, x_b in sig_gaps:
            mid_g = (x_a + x_b) / 2.0
            if mid_g < central_lo or mid_g > central_hi:
                continue
            if (x_b - x_a) < _COL_MIN_GUTTER_WIDTH:
                continue
            n_gutter_voter_words += n_words
            break

    voting_word_fraction = (
        n_gutter_voter_words / n_gutter_spanner_words
        if n_gutter_spanner_words > 0 else 0.0
    )

    # ----- Stage 7: compose confidence + decide -----
    # The confidence formula leans on signals that are robust to
    # asymmetric column heights:
    #   - peak_ratio: fraction of spanning lines that voted. A real
    #     gutter has nearly all spanning lines voting; a table band
    #     has only the table rows voting (body rows are spanning but
    #     gap-less).
    #   - voting_word_fraction: among lines that span the candidate
    #     gutter, what share of their words sit in lines that voted for
    #     a gap there. Penalises word-sparse table bands.
    #   - thirds: peak supporters must populate >= 2 of 3 vertical
    #     thirds of the page.
    # voter_text_coverage and side_balance are computed for
    # diagnostics only -- they failed on legitimate asymmetric
    # layouts in earlier revisions.
    peak_ratio = peak / max(n_spanning, 1)              # 0..1
    peak_ratio_score = min(1.0, peak_ratio / 0.70)      # saturates at 70 %
    word_fraction_score = min(1.0, voting_word_fraction / 0.85)  # at 85 %
    thirds_score = min(1.0, n_thirds / 2.0)             # 1.0 at 2/3 thirds

    confidence = (
        0.40 * peak_ratio_score
        + 0.40 * word_fraction_score
        + 0.20 * thirds_score
    )

    full_details: Dict[str, Any] = {
        **base_details,
        "peak": peak,
        "peak_ratio": peak_ratio,
        "gutter_width": gutter_width,
        "gutter_x_candidate": gutter_x,
        "n_peak_voters": n_peak_voters,
        "voter_y_span": voter_y_span,
        "text_y_span": text_y_span,
        "voter_text_coverage": voter_text_coverage,
        "n_gutter_voter_words": n_gutter_voter_words,
        "n_gutter_spanner_words": n_gutter_spanner_words,
        "voting_word_fraction": voting_word_fraction,
        "n_thirds_with_votes": n_thirds,
        "n_left_only_lines": n_left_only,
        "n_right_only_lines": n_right_only,
        "side_balance": side_balance,
        "confidence": confidence,
    }

    # Hard rejects -- each one is a structural disqualifier
    # independent of the confidence arithmetic. Either gate that fires
    # is allowed to be overridden by a projection-based rescue when a
    # raster getter is available and the candidate is high enough
    # confidence to be worth validating visually. See
    # ``_validate_gutter_with_projection`` for the validator and
    # ``_COL_RESCUE_*`` constants for the policy.
    hard_reject_reason: Optional[str] = None
    if voting_word_fraction < _COL_MIN_VOTING_WORD_FRACTION:
        hard_reject_reason = (
            "voting lines account for too small a share of "
            "spanning-line words"
        )
    elif confidence < _COL_MIN_CONFIDENCE:
        hard_reject_reason = "confidence below threshold"

    if hard_reject_reason is None:
        return ColumnDetectionResult(gutter_x, confidence, full_details)

    rescue_eligible = (
        raster_getter is not None
        and confidence >= _COL_RESCUE_MIN_CONFIDENCE
    )
    if rescue_eligible:
        rescue = _validate_gutter_with_projection(
            raster_getter, gutter_x, gutter_width, page_w,
        )
        full_details = {
            **full_details,
            "hard_reject_reason": hard_reject_reason,
            "rescue": rescue,
        }
        if rescue.get("accepted"):
            full_details["rescued_by_projection"] = True
            return ColumnDetectionResult(
                gutter_x, confidence, full_details,
            )

    return ColumnDetectionResult(
        None, confidence,
        {**full_details, "reason": hard_reject_reason},
    )


def _word_center_x(w: Dict[str, Any]) -> Optional[float]:
    try:
        return (float(w["x0"]) + float(w["x1"])) / 2.0
    except (KeyError, ValueError, TypeError):
        return None


def _line_side(
    line: List[Dict[str, Any]],
    gutter_x: Optional[float],
) -> str:
    """Classify a line as 'left', 'right', or 'wide' (or 'any' when no
    gutter is known). Side is decided by the x-centre of constituent
    words: a line with words on both sides of the gutter is wide."""
    if gutter_x is None:
        return "any"
    lefts = 0
    rights = 0
    for w in line:
        cx = _word_center_x(w)
        if cx is None:
            continue
        if cx < gutter_x:
            lefts += 1
        else:
            rights += 1
    if lefts > 0 and rights > 0:
        return "wide"
    if lefts > 0:
        return "left"
    return "right"


def _resolve_line_sides(
    lines: List[List[Dict[str, Any]]],
    raw_line_ids: List[int],
    gutter_x: Optional[float],
) -> List[str]:
    """Per-line side labels with wide propagated across split segments.

    ``_group_words_into_lines`` may split one y-band into several lines at
    large horizontal gaps. If any segment of that band is wide, every
    sibling segment is treated as wide so column blocks cannot absorb
    fragments of a full-width heading."""
    sides = [_line_side(line, gutter_x) for line in lines]
    if gutter_x is None or not lines:
        return sides
    by_raw: Dict[int, List[int]] = defaultdict(list)
    for i, raw_id in enumerate(raw_line_ids):
        by_raw[raw_id].append(i)
    for indices in by_raw.values():
        if any(sides[i] == "wide" for i in indices):
            for i in indices:
                sides[i] = "wide"
    return sides


def _region_column_side(
    region: "LayoutRegion",
    gutter_x: Optional[float],
    page_w: Optional[float],
) -> str:
    """Classify a region's column membership: ``'left'``, ``'right'``, or
    ``'wide'`` (``'any'`` when no gutter is known).

    A region is *wide* when it genuinely straddles the gutter (with a small
    slack) and is more than 40 % of the page wide; otherwise it is assigned
    to left or right by its centroid x. Matches the wide definition used by
    ``_reading_order`` so that column-category decisions stay consistent
    across merging and ordering."""
    if gutter_x is None:
        return "any"
    x0, _, x1, _ = region.bbox
    width = x1 - x0
    if (page_w is not None and width > 0.40 * page_w
            and x0 < gutter_x - 5.0 and x1 > gutter_x + 5.0):
        return "wide"
    cx = (x0 + x1) / 2.0
    return "left" if cx < gutter_x else "right"


def _build_line_side_meta(
    all_words: Optional[List[Dict[str, Any]]],
    gutter_x: Optional[float],
) -> List[Tuple[Tuple[float, float, float, float], str]]:
    """Per-line bbox + resolved column side for ``_region_side``."""
    if not all_words or gutter_x is None:
        return []
    lines, raw_ids = _group_words_into_lines(all_words, gutter_x=gutter_x)
    sides = _resolve_line_sides(lines, raw_ids, gutter_x)
    line_meta: List[Tuple[Tuple[float, float, float, float], str]] = []
    for line, side in zip(lines, sides):
        if not line:
            continue
        try:
            lx0 = min(float(w["x0"]) for w in line)
            lx1 = max(float(w["x1"]) for w in line)
            ly0 = min(float(w["top"]) for w in line)
            ly1 = max(float(w["bottom"]) for w in line)
        except (KeyError, ValueError, TypeError):
            continue
        line_meta.append(((lx0, ly0, lx1, ly1), side))
    return line_meta


def _region_side(
    region: LayoutRegion,
    gutter_x: Optional[float],
    page_w: float,
    line_meta: List[Tuple[Tuple[float, float, float, float], str]],
) -> str:
    """Classify a region's column membership from line sides or bbox fallback.

    TEXT / LIST regions aggregate the sides of lines whose centroid sits
    inside the region's bbox. TABLE / IMAGE regions fall back to
    ``_region_column_side``. Returns ``'any'`` when no gutter is known.
    """
    if gutter_x is None:
        return "any"
    if region.type not in (LayoutRegionType.TEXT, LayoutRegionType.LIST):
        return _region_column_side(region, gutter_x, page_w)
    rx0, ry0, rx1, ry1 = region.bbox
    seen: List[str] = []
    for (lx0, ly0, lx1, ly1), s in line_meta:
        cx = (lx0 + lx1) / 2.0
        cy = (ly0 + ly1) / 2.0
        if rx0 <= cx <= rx1 and ry0 <= cy <= ry1:
            seen.append(s)
    if not seen:
        return _region_column_side(region, gutter_x, page_w)
    if "wide" in seen:
        return "wide"
    has_l = "left" in seen
    has_r = "right" in seen
    if has_l and has_r:
        return "wide"
    return "left" if has_l else "right"


# --------------------------------------------------------------------------- #
# Vector-bullet detection
# --------------------------------------------------------------------------- #

def _find_vector_bullets(
    page,
    all_words: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    sources: List[Dict[str, Any]] = []
    try:
        sources.extend(page.curves or [])
        sources.extend(page.rects or [])
    except Exception:
        return []

    if not sources:
        return []

    candidates: List[Tuple[float, float, float, float, float]] = []
    for v in sources:
        try:
            x0 = float(v["x0"]); x1 = float(v["x1"])
            y0 = float(v["top"]); y1 = float(v["bottom"])
        except (KeyError, ValueError, TypeError):
            continue
        w_v = x1 - x0
        h_v = y1 - y0
        if w_v < 1.0 or w_v > 12.0 or h_v < 1.0 or h_v > 12.0:
            continue
        if min(w_v, h_v) / max(w_v, h_v) < 0.5:
            continue
        cy = (y0 + y1) / 2.0
        ref_h = max(h_v, 6.0)
        has_text_right = False
        for w in all_words:
            try:
                wx0 = float(w["x0"])
                wy_cy = (float(w["top"]) + float(w["bottom"])) / 2.0
            except (KeyError, ValueError, TypeError):
                continue
            if wx0 < x1 - 0.5:
                continue
            if wx0 - x1 > 40.0:
                continue
            if abs(wy_cy - cy) > ref_h:
                continue
            has_text_right = True
            break
        if not has_text_right:
            continue
        candidates.append((x0, y0, x1, y1, h_v))

    if not candidates:
        return []

    by_x: Dict[int, List[Tuple[float, float, float, float, float]]] = defaultdict(list)
    for c in candidates:
        x_key = int(round(c[0] / 2.0) * 2)
        by_x[x_key].append(c)

    bullets: List[Dict[str, Any]] = []
    for x_key, group in by_x.items():
        if len(group) < 2:
            continue
        for x0, y0, x1, y1, h_v in group:
            bullets.append({
                "text": "\u2022",
                "x0": x0,
                "x1": x1,
                "top": y0,
                "bottom": y1,
                "size": max(8.0, h_v * 2.0),
                "fontname": "_synthetic_bullet",
                "synthetic": True,  # the origin: made up here, not in the text layer (the font name is not the test)
            })
    return bullets


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #

class DocumentRasterCache:
    """Lazy per-document raster cache.

    With ``num_pages`` it holds one window of ``window`` consecutive pages and
    renders the next window on a miss, so memory stays flat however long the
    document is (a full render of a 500-page filing at 150 DPI is ~3.5 GB of
    arrays, built in the raster worker and copied to this process). Without
    ``num_pages`` it renders every page on first use.
    """

    def __init__(
        self,
        pdf_path: str,
        dpi: int = _DPI,
        num_pages: Optional[int] = None,
        window: int = _RASTER_WINDOW_PAGES,
    ) -> None:
        self._pdf_path = pdf_path
        self._dpi = dpi
        self._num_pages = num_pages
        self._window = max(1, window)
        self._cache: Optional[Dict[int, Tuple[np.ndarray, float]]] = None

    def get(self, page_number: int) -> Tuple[np.ndarray, float]:
        if self._num_pages is None:
            if self._cache is None:
                self._cache = _render_all_pages(self._pdf_path, self._dpi)
        elif self._cache is None or page_number not in self._cache:
            last = min(page_number + self._window - 1, self._num_pages)
            # Drop the old window before rendering, so two are never held at once.
            self._cache = None
            self._cache = _render_page_batch(
                self._pdf_path, list(range(page_number, last + 1)), self._dpi
            )
        return self._cache[page_number]


class _VectorPrimitiveCounter(PDFDevice):
    """Counts path-painting sub-paths without building any layout object.

    Splits multi-``m`` shapes the same way
    ``pdfminer.converter.PDFLayoutAnalyzer.paint_path`` does, so the total
    matches ``len(page.lines) + len(page.rects) + len(page.curves)`` --
    but it never allocates an ``LTLine``/``LTRect``/``LTCurve`` and never
    touches text or images, so a page with hundreds of thousands of
    primitives doesn't pay for materializing them just to be counted.
    """

    def __init__(self, rsrcmgr) -> None:
        super().__init__(rsrcmgr)
        self.count = 0

    def paint_path(self, gstate, stroke, fill, evenodd, path) -> None:
        shape = "".join(seg[0] for seg in path)
        if shape[:1] != "m":
            return
        if shape.count("m") > 1:
            for m in re.finditer(r"m[^m]+", shape):
                self.paint_path(gstate, stroke, fill, evenodd, path[m.start(0):m.end(0)])
        else:
            self.count += 1


def _count_vector_primitives(page) -> int:
    try:
        device = _VectorPrimitiveCounter(page.pdf.rsrcmgr)
        PDFPageInterpreter(page.pdf.rsrcmgr, device).process_page(page.page_obj)
        return device.count
    except Exception:
        return 0


def _full_page_image_region(
    page,
    page_w: float,
    page_h: float,
    pdf_path: Optional[str],
    raster_cache: Optional[DocumentRasterCache],
) -> LayoutRegion:
    img_rgb, scale = _rasterize_page(
        page, _DPI, pdf_path=pdf_path, raster_cache=raster_cache
    )
    full_bbox = (0.0, 0.0, page_w, page_h)
    region = LayoutRegion(type=LayoutRegionType.IMAGE, bbox=full_bbox)
    region.image_data, region.image_ext = _crop_image(img_rgb, full_bbox, scale)
    return region


def extract_layout_regions(
    page,
    pdf_path: Optional[str] = None,
    raster_cache: Optional[DocumentRasterCache] = None,
    model_raster_cache: Optional[DocumentRasterCache] = None,
    table_collector: "TableJobCollector | None" = None,
    page_index: int = 0,
    table_emitter: "TableEmitter | None" = None,
) -> List[LayoutRegion]:
    try:
        return _extract_layout_regions(
            page, pdf_path, raster_cache, model_raster_cache,
            table_collector=table_collector, page_index=page_index, table_emitter=table_emitter,
        )
    finally:
        # The entry holds the page's object lists, which the caller frees with page.close().
        _OBJECT_BOXES.pop(page, None)


def _extract_layout_regions(
    page: "Page",
    pdf_path: Optional[str],
    raster_cache: Optional[DocumentRasterCache],
    model_raster_cache: Optional[DocumentRasterCache],
    *,
    table_collector: "TableJobCollector | None" = None,
    page_index: int = 0,
    table_emitter: "TableEmitter | None" = None,
) -> list[LayoutRegion]:
    page_w = float(page.width)
    page_h = float(page.height)

    n_vectors = _count_vector_primitives(page)
    if n_vectors > _MAX_VECTOR_PRIMITIVES:
        return [
            _full_page_image_region(
                page, page_w, page_h, pdf_path, raster_cache
            )
        ]

    try:
        all_words = page.extract_words(
            extra_attrs=["fontname", "size"],
            keep_blank_chars=False,
            use_text_flow=True,
            x_tolerance_ratio=0.15,
        )
    except Exception:
        all_words = []

    if all_words:
        vec_bullets = _find_vector_bullets(page, all_words)
        if vec_bullets:
            all_words = list(all_words) + vec_bullets
            all_words.sort(key=lambda w: (float(w["top"]), float(w["x0"])))

    if not all_words:
        try:
            n_embed = len(page.images or [])
        except Exception:
            n_embed = 0
        if n_vectors < 5 and n_embed == 0:
            return [
                _full_page_image_region(
                    page, page_w, page_h, pdf_path, raster_cache
                )
            ]

    # Identify striped-fill code-frame regions once and thread them
    # down to both table detection (so the false-positive TABLE
    # candidates are suppressed) and vector-block segmentation (so the
    # same stripes don't cluster into a vector graphic that would then
    # be promoted to IMAGE). Both consumers expand the bbox by a small
    # margin for membership tests; see the helper docs.
    stripe_frames = _detect_uniform_fill_stripe_regions(page)

    table_regions = _detect_tables(
        page, page_w, page_h, all_words,
        stripe_frames=stripe_frames,
    )
    model_boxes = _detect_model_boxes(page, pdf_path, model_raster_cache) if all_words else None
    suppressed_boxes: list[tuple[float, float, float, float]] = []
    if model_boxes:
        table_regions = _prefer_model_tables(
            page, page_w, page_h, table_regions, all_words, model_boxes["table"],
        )
        table_regions, suppressed_boxes = _apply_table_evidence(
            page, page_w, page_h, table_regions, all_words, model_boxes["table"],
            collector=table_collector, page_index=page_index, emitter=table_emitter,
        )

    _raster: Dict[str, Any] = {}

    def _get_raster() -> Tuple[np.ndarray, float]:
        if "img" not in _raster:
            _raster["img"], _raster["scale"] = _rasterize_page(
                page, _DPI, pdf_path=pdf_path, raster_cache=raster_cache
            )
        return _raster["img"], _raster["scale"]

    tail = {
        "page": page, "page_w": page_w, "page_h": page_h, "all_words": all_words, "suppressed_boxes": suppressed_boxes,
        "model_boxes": model_boxes, "stripe_frames": stripe_frames, "get_raster": _get_raster,
        # Only a page that holds a model grid owns words as hybrid does; with none it is the evidence page.
        "exclusive_words": table_emitter is not None and bool(table_emitter.page_swaps()),
    }
    ordered = _page_tail(table_regions=table_regions, **tail)
    # The model grids must have come through the page pass whole, each in its own box; if not, this page is the evidence
    # result (the tail is deterministic, so the rerun from the evidence regions, with evidence mode's word ownership, is
    # the evidence mode's page).
    if table_emitter is not None and table_emitter.page_swaps() and table_emitter.violations(ordered, all_words):
        table_emitter.tail_conflict()
        ordered = _page_tail(table_regions=table_emitter.evidence_copy(), **{**tail, "exclusive_words": False})
    if table_emitter is not None:
        table_emitter.finalize_page()
    ordered = _split_side_by_side_tables(ordered, page, all_words, page_w, page_h)
    # After every grid is chosen: the choices prefer more columns, and the sign
    # columns this removes would otherwise count.
    for region in ordered:
        if region.type == LayoutRegionType.TABLE and region.table_grid and not region.from_model_grid:
            _merge_table_currency_columns(region)
    out = _inject_hyperlinks_into_regions(ordered, page, all_words)
    from app.modules.parsers.pdf import table_reconcile

    if table_reconcile.table_extraction_mode() == "shadow":
        # On the final regions: a merge or split after the table pass makes a new region, and the report describes the
        # grid the parser publishes, once per surviving table.
        table_reconcile.shadow_hybrid(page, page_w, page_h, out, all_words)
    return out


def _page_tail(
    *, page: "Page", page_w: float, page_h: float, all_words: list[dict[str, Any]], table_regions: list[LayoutRegion],
    suppressed_boxes: list[tuple[float, float, float, float]], model_boxes: Optional[dict[str, list[Any]]],
    stripe_frames: list[tuple[float, float, float, float]], get_raster: Callable[[], tuple[np.ndarray, float]],
    exclusive_words: bool = False,
) -> list[LayoutRegion]:
    """Everything after the table decisions: gutter, blocks, images, text classification, overlap resolution, ordering.
    Deterministic in its inputs; the hybrid mode calls it a second time for a page whose model grids did not survive."""
    _get_raster = get_raster
    # Detect column gutter once -- threaded through everything that does
    # line grouping or reading-order sorting. Stays None on single-column
    # pages so the rest of the pipeline behaves exactly as before. The
    # detector now returns a result object carrying confidence and
    # diagnostics; downstream code only uses ``gutter_x``.
    _col_result = _detect_page_columns(
        all_words, page_w, page_h,
        table_bboxes=[r.bbox for r in table_regions],
        raster_getter=_get_raster,
    )
    gutter_x = _col_result.gutter_x
    h_rules: List[float] = []
    try:
        for ln in (page.lines or []):
            x0_l = float(ln["x0"]); x1_l = float(ln["x1"])
            y0_l = float(ln["top"]); y1_l = float(ln["bottom"])
            if abs(y1_l - y0_l) < 2.0 and (x1_l - x0_l) >= 0.5 * page_w:
                h_rules.append((y0_l + y1_l) / 2.0)
    except Exception:
        pass

    block_boxes = _segment_blocks_native(
        all_words, page_w, page_h, h_rules, gutter_x=gutter_x,
    )

    block_boxes = block_boxes + _segment_vector_blocks(
        page, block_boxes, page_w, page_h,
        gutter_x=gutter_x,
        stripe_frames=stripe_frames,
    )

    image_regions = _detect_images(
        page, _get_raster, block_boxes,
        existing=table_regions,
        all_words=all_words,
    )
    if model_boxes:
        pictures = model_boxes["picture"]
        if model_boxes.get("gate_only"):
            pictures = _gate_pictures_outside(pictures, image_regions, page_w, page_h)
        image_regions, table_regions = _prefer_model_pictures(
            image_regions, table_regions, pictures, page_w, page_h,
            table_boxes=model_boxes["table"],
        )

    table_regions = table_regions + _detect_aligned_tables(
        page, page_w, page_h, all_words,
        existing=table_regions + image_regions + [
            LayoutRegion(type=LayoutRegionType.TEXT, bbox=b) for b in suppressed_boxes
        ],
        gutter_x=gutter_x,
    )
    higher_priority = image_regions + table_regions

    text_list_regions = _classify_text_blocks(
        block_boxes, higher_priority, all_words, gutter_x=gutter_x, exclusive_words=exclusive_words,
    )

    resolved = _resolve_overlaps(
        table_regions + image_regions + text_list_regions,
        page=page, all_words=all_words, page_w=page_w, page_h=page_h,
        gutter_x=gutter_x,
    )

    # Fold chart furniture (axis tick labels, axis titles, legends/colour
    # keys) that sit just outside an IMAGE back into that image, so the chart
    # is captured as one figure. Any image whose bbox grows has its cached
    # crop invalidated by _merge_regions and is re-rasterized below.
    resolved = _absorb_labels_into_images(
        resolved, page_w, page_h, gutter_x=gutter_x, all_words=all_words,
    )

    # Synthesize TEXT regions for any page words not covered by detection.
    # The follow-up _resolve_overlaps below absorbs them into adjacent
    # regions where appropriate; _merge_small_text_regions later sweeps up
    # short fragments. This step only emits the candidates.
    resolved = _detect_stray_text_regions(
        resolved, all_words, gutter_x=gutter_x,
    )

    resolved = _resolve_overlaps(
        resolved, page=page, all_words=all_words,
        page_w=page_w, page_h=page_h, gutter_x=gutter_x,
    )

    resolved = _demote_lossy_tables(resolved, all_words, gutter_x=gutter_x)

    needs_raster = any(
        r.type == LayoutRegionType.IMAGE and r.image_data is None
        for r in resolved
    )
    if needs_raster:
        img_rgb, scale = _get_raster()
        for r in resolved:
            if r.type == LayoutRegionType.IMAGE and r.image_data is None:
                r.image_data, r.image_ext = _crop_image(img_rgb, r.bbox, scale)

    ordered = _reading_order(
        resolved, page_w, page_h, gutter_x=gutter_x, all_words=all_words,
    )

    # Fold short TEXT regions into a closer adjacent TEXT region in
    # reading order. Tables, lists, and images act as boundaries.
    merged = _merge_small_text_regions(ordered)

    # The merge unions bboxes, which can newly overlap a sibling or
    # leave the regions in an order that no longer reflects the union
    # bbox positions -- redo the resolve + reading-order pass.
    merged = _resolve_overlaps(
        merged, page=page, all_words=all_words,
        page_w=page_w, page_h=page_h, gutter_x=gutter_x,
    )
    ordered = _reading_order(
        merged, page_w, page_h, gutter_x=gutter_x, all_words=all_words,
    )
    _attach_image_text(ordered, all_words)
    _link_captions(ordered, page_h, [
        (fx0 * page_w, fy0 * page_h, fx1 * page_w, fy1 * page_h)
        for (fx0, fy0, fx1, fy1), _s in (model_boxes or {}).get("caption", [])
    ])
    return ordered


# "Figure 3", "Fig. 2a", "图 6-3-1", "Chart 4": how a figure caption opens.
_CAPTION_START = re.compile(
    r"^\s*(?:fig(?:ure)?s?|chart|graph|exhibit|plate|photo|diagram|illustration|scheme|map|图|圖)"
    r"\s*\.?\s*[\dIVXivx一二三四五六七八九十(（]",
    re.IGNORECASE,
)
# A caption sits within this share of the page height above or below its figure.
_CAPTION_MAX_GAP = 0.06


def _link_captions(
    regions: list[LayoutRegion],
    page_h: float,
    caption_boxes: list[tuple[float, float, float, float]],
) -> None:
    """Set each IMAGE region's caption to the nearest caption text above or below it.

    A TEXT region is a caption when the layout model boxed it as one or it opens
    like one ("Figure 3"). Pairs are taken closest first, one caption per figure.
    """
    def is_caption(r: LayoutRegion) -> bool:
        return r.type == LayoutRegionType.TEXT and bool(r.text.strip()) and (
            bool(_CAPTION_START.match(r.text))
            or any(_overlap_ratio(r.bbox, b) >= 0.5 for b in caption_boxes)
        )

    images = [r for r in regions if r.type == LayoutRegionType.IMAGE]
    captions = [r for r in regions if is_caption(r)]
    pairs = []
    for img in images:
        for cap in captions:
            h_overlap = min(img.bbox[2], cap.bbox[2]) - max(img.bbox[0], cap.bbox[0])
            narrower = min(img.bbox[2] - img.bbox[0], cap.bbox[2] - cap.bbox[0])
            gap = max(cap.bbox[1] - img.bbox[3], img.bbox[1] - cap.bbox[3])
            if h_overlap >= 0.3 * narrower and gap <= _CAPTION_MAX_GAP * page_h:
                pairs.append((gap, id(img), id(cap), img, cap))
    used: set = set()
    for _gap, img_id, cap_id, img, cap in sorted(pairs, key=lambda p: p[0]):
        if img_id not in used and cap_id not in used:
            img.caption = cap.text.strip()
            used.update((img_id, cap_id))


def _attach_image_text(
    regions: list[LayoutRegion], all_words: list[dict[str, Any]],
) -> None:
    """Set each IMAGE region's text to the page words inside it that no other
    region holds: chart labels and values, text printed over a photo.

    The image crop keeps them only as pixels, so the processor emits this text
    alongside the image to keep it searchable.
    """
    others = [r.bbox for r in regions if r.type != LayoutRegionType.IMAGE]
    for r in regions:
        if r.type != LayoutRegionType.IMAGE:
            continue
        words = [
            w for w in all_words
            if _word_center_in_bbox(w, r.bbox)
            and not any(_word_center_in_bbox(w, b) for b in others)
            and str(w.get("fontname", "")) != "_synthetic_bullet"
        ]
        lines, _ = _group_words_into_lines(words)
        r.text = "\n".join(" ".join(w["text"] for w in ln) for ln in lines).strip()


# --------------------------------------------------------------------------- #
# Step 2: Native block segmentation
# --------------------------------------------------------------------------- #

def _segment_blocks_native(
    all_words: List[Dict[str, Any]],
    page_w: float,
    page_h: float,
    h_rules: Optional[List[float]] = None,
    gutter_x: Optional[float] = None,
) -> List[Tuple[float, float, float, float]]:
    """Group word-lines into blocks. When `gutter_x` is given, each block
    is restricted to a single side (left / right / wide) -- a wide heading
    cannot absorb a line of column body text just because they y-stack
    closely, and column lines never attach across the gutter."""
    if not all_words:
        return []

    lines, raw_line_ids = _group_words_into_lines(all_words, gutter_x=gutter_x)
    if not lines:
        return []

    line_sides = _resolve_line_sides(lines, raw_line_ids, gutter_x)
    line_records: List[Dict[str, Any]] = []
    for line, side in zip(lines, line_sides):
        if not line:
            continue
        try:
            x0 = min(float(w["x0"]) for w in line)
            x1 = max(float(w["x1"]) for w in line)
            y0 = min(float(w["top"]) for w in line)
            y1 = max(float(w["bottom"]) for w in line)
        except (KeyError, ValueError, TypeError):
            continue
        sizes: List[float] = []
        for w in line:
            s = w.get("size")
            if s is None:
                continue
            try:
                sizes.append(float(s))
            except (TypeError, ValueError):
                pass
        avg_size = (sum(sizes) / len(sizes)) if sizes else max(1.0, y1 - y0)
        line_records.append({
            "x0": x0, "y0": y0, "x1": x1, "y1": y1,
            "size": max(1.0, avg_size),
            "h": max(1.0, y1 - y0),
            "side": side,
        })

    if not line_records:
        return []

    line_records.sort(key=lambda r: (r["y0"], r["x0"]))

    open_blocks: List[Dict[str, Any]] = []
    closed_blocks: List[Dict[str, Any]] = []

    for lr in line_records:
        x0, y0, x1, y1 = lr["x0"], lr["y0"], lr["x1"], lr["y1"]
        size = lr["size"]
        h = lr["h"]
        side = lr["side"]
        line_w = max(1e-6, x1 - x0)

        still_open: List[Dict[str, Any]] = []
        for blk in open_blocks:
            v_gap = y0 - blk["y1"]
            ref_h = max(blk["last_h"], h, blk["size"])
            crosses_rule = False
            if h_rules:
                for ry in h_rules:
                    if blk["y1"] < ry < y0:
                        crosses_rule = True
                        break
            if not crosses_rule and v_gap < ref_h * 1.5:
                still_open.append(blk)
            else:
                closed_blocks.append(blk)
        open_blocks = still_open

        best: Optional[Dict[str, Any]] = None
        best_score = 0.0
        for blk in open_blocks:
            # Column constraint: when a gutter is known, blocks and lines
            # must agree on side. A 'wide' block (heading) does not accept
            # left/right column lines, and a column block does not accept
            # the other column's lines or wide lines.
            if gutter_x is not None and side != blk["side"]:
                continue
            blk_w = max(1e-6, blk["x1"] - blk["x0"])
            ox0 = max(x0, blk["x0"])
            ox1 = min(x1, blk["x1"])
            overlap = max(0.0, ox1 - ox0)
            if overlap <= 0.0:
                continue
            overlap_ratio = overlap / min(line_w, blk_w)
            if overlap_ratio < 0.3:
                continue
            size_ratio = min(size, blk["size"]) / max(size, blk["size"])
            if size_ratio < 0.55:
                continue
            score = overlap_ratio * size_ratio
            if score > best_score:
                best_score = score
                best = blk

        if best is not None:
            best["x0"] = min(best["x0"], x0)
            best["x1"] = max(best["x1"], x1)
            best["y1"] = max(best["y1"], y1)
            best["last_h"] = h
            best["size"] = max(best["size"], size)
        else:
            open_blocks.append({
                "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                "size": size, "last_h": h,
                "side": side,
            })

    closed_blocks.extend(open_blocks)

    out: List[Tuple[float, float, float, float]] = []
    for blk in closed_blocks:
        x0 = max(0.0, blk["x0"])
        y0 = max(0.0, blk["y0"])
        x1 = min(page_w, blk["x1"])
        y1 = min(page_h, blk["y1"])
        if x1 - x0 < 5.0 or y1 - y0 < 5.0:
            continue
        out.append((x0, y0, x1, y1))
    return out


def _segment_vector_blocks(
    page,
    text_blocks: List[Tuple[float, float, float, float]],
    page_w: float,
    page_h: float,
    max_gap: float = 25.0,
    min_members: int = 5,
    gutter_x: Optional[float] = None,
    stripe_frames: Optional[List[Tuple[float, float, float, float]]] = None,
) -> List[Tuple[float, float, float, float]]:
    vecs: List[Tuple[float, float, float, float]] = []
    try:
        sources = (
            list(page.lines or [])
            + list(page.rects or [])
            + list(page.curves or [])
        )
    except Exception:
        sources = []

    # Primitives lying inside a striped-fill code-frame region are part
    # of that frame's rendering (stripe rects, margin strips, outer
    # border lines) rather than a real vector graphic. Excluding them
    # prevents the union-find clustering below from synthesising a
    # page-spanning vector cluster that would later be promoted to
    # IMAGE by ``_detect_images``. Membership is tested against a
    # slightly inflated bbox so the frame's margin strips and outer
    # border lines -- which sit just outside the body-strip cluster
    # bbox -- are caught too. Code blocks rendered as a single large
    # fill (no stripe pattern) produce no stripe_frames and so are
    # unaffected, preserving the existing IMAGE classification for
    # that case.
    _STRIPE_FRAME_INFLATE = 6.0

    def _inside_stripe_frame(
        bbox: Tuple[float, float, float, float],
    ) -> bool:
        if not stripe_frames:
            return False
        for sf in stripe_frames:
            ex_sf = (
                sf[0] - _STRIPE_FRAME_INFLATE,
                sf[1] - _STRIPE_FRAME_INFLATE,
                sf[2] + _STRIPE_FRAME_INFLATE,
                sf[3] + _STRIPE_FRAME_INFLATE,
            )
            if _overlap_ratio(bbox, ex_sf) >= 0.9:
                return True
        return False

    for v in sources:
        try:
            bbox = (
                float(v["x0"]), float(v["top"]),
                float(v["x1"]), float(v["bottom"]),
            )
        except (KeyError, ValueError, TypeError):
            continue
        if bbox[2] < bbox[0] or bbox[3] < bbox[1]:
            continue
        bw = bbox[2] - bbox[0]
        bh = bbox[3] - bbox[1]
        if bw >= 0.85 * page_w and bh < 3.0:
            continue
        if bh >= 0.85 * page_h and bw < 3.0:
            continue
        check_bbox = _inflate_if_thin(bbox, eps=1.0)
        if _inside_stripe_frame(check_bbox):
            continue
        if any(_overlap_ratio(check_bbox, tb) > 0.6 for tb in text_blocks):
            continue
        vecs.append(bbox)

    n = len(vecs)
    if n < min_members:
        return []

    # Per-vector column side, parallel to ``vecs``. When a gutter is
    # known, the union-find below refuses to merge a strictly-left
    # member with a strictly-right one -- without this gate, the
    # frame around a left-column code block and the rendered line
    # backgrounds of a right-column code block (each typically only
    # ~10 PDF points from the gutter edge) get bridged by the 25-pt
    # clustering inflation, producing a single cross-gutter cluster.
    # 'wide' is reserved for primitives that genuinely straddle the
    # gutter (with the same width / slack criteria as
    # ``_region_column_side``); those remain compatible with either
    # side so a real full-width vector (e.g. a horizontal rule that
    # somehow escaped the early thin-line filter) still clusters
    # normally. On single-column pages (``gutter_x is None``) every
    # vector is labelled 'any' and the gate is a no-op.
    sides: List[str] = []
    for b in vecs:
        if gutter_x is None:
            sides.append("any")
            continue
        bx0, _, bx1, _ = b
        bw = bx1 - bx0
        if (bw > 0.40 * page_w
                and bx0 < gutter_x - 5.0 and bx1 > gutter_x + 5.0):
            sides.append("wide")
        else:
            cx = (bx0 + bx1) / 2.0
            sides.append("left" if cx < gutter_x else "right")

    half = max_gap / 2.0
    expanded = [
        (b[0] - half, b[1] - half, b[2] + half, b[3] + half) for b in vecs
    ]

    parent = list(range(n))

    def _find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def _union(i: int, j: int) -> None:
        ri, rj = _find(i), _find(j)
        if ri != rj:
            parent[ri] = rj

    order = sorted(range(n), key=lambda k: expanded[k][0])
    for a in range(n):
        ia = order[a]
        ex_a = expanded[ia]
        sa = sides[ia]
        for b in range(a + 1, n):
            ib = order[b]
            ex_b = expanded[ib]
            if ex_b[0] > ex_a[2]:
                break
            if gutter_x is not None:
                sb = sides[ib]
                # Refuse to bridge across the gutter unless one side is
                # a genuinely wide primitive. Same compatibility rule
                # as ``_segment_blocks_native``'s side gate.
                if sa != sb and sa != "wide" and sb != "wide":
                    continue
            if (ex_a[0] <= ex_b[2] and ex_a[2] >= ex_b[0]
                    and ex_a[1] <= ex_b[3] and ex_a[3] >= ex_b[1]):
                _union(ia, ib)

    groups: Dict[int, Dict[str, float]] = {}
    counts: Dict[int, int] = {}
    for i, b in enumerate(vecs):
        r = _find(i)
        counts[r] = counts.get(r, 0) + 1
        if r not in groups:
            groups[r] = {"x0": b[0], "y0": b[1], "x1": b[2], "y1": b[3]}
        else:
            g = groups[r]
            g["x0"] = min(g["x0"], b[0])
            g["y0"] = min(g["y0"], b[1])
            g["x1"] = max(g["x1"], b[2])
            g["y1"] = max(g["y1"], b[3])

    out: List[Tuple[float, float, float, float]] = []
    for r, g in groups.items():
        if counts[r] < min_members:
            continue
        bbox = (
            max(0.0, g["x0"]),
            max(0.0, g["y0"]),
            min(page_w, g["x1"]),
            min(page_h, g["y1"]),
        )
        if (bbox[2] - bbox[0]) < 20.0 or (bbox[3] - bbox[1]) < 20.0:
            continue
        if (bbox[2] - bbox[0]) >= 0.95 * page_w and (bbox[3] - bbox[1]) >= 0.95 * page_h:
            continue
        out.append(bbox)
    return out


# --------------------------------------------------------------------------- #
# Striped-fill frame detection
#
# Some code-block environments (e.g. LaTeX ``listings`` framed/coloured
# variants) draw their background as a stack of thin filled rectangles
# -- one strip per text line -- rather than as a single fill. That
# rendering pattern mimics a fully-ruled table at the vector level and
# causes both ``page.find_tables()`` and ``_detect_table_boxes_from_vectors``
# to emit false-positive TABLE candidates spanning the entire code
# block.
#
# The helpers below identify such striped-fill regions so the table
# detector can skip candidates that lie inside one. Three independent
# defenses are stacked to keep this from regressing on genuine banded
# data tables:
#
#   1. Structural -- a stripe cluster requires multiple fill rects with
#      matching x-extents, matching color, and edge-to-edge vertical
#      tiling. Zebra-striped rows fail this because they alternate fill
#      with white. Small callouts fail the count threshold.
#   2. Structural -- the cluster bbox must contain no internal column
#      rules or interior horizontal rules. Bordered/ruled tables with
#      coloured rows fail this gate.
#   3. Semantic -- the chars inside the cluster must be predominantly
#      monospace, by font-name match or width-uniformity. Data tables
#      using a proportional font fail this gate.
#
# A real banded data table would have to fail all three gates
# simultaneously to be wrongly suppressed.
# --------------------------------------------------------------------------- #

# Minimum number of fill rectangles in a stripe cluster. Below this
# count the pattern is more likely a small highlighted callout than a
# code-block frame. Tune up if false positives appear on short tables
# with row backgrounds.
_STRIPE_MIN_COUNT = 6

# Maximum |dx| between consecutive stripes' x0 (and x1) for them to be
# treated as horizontally aligned. Tight enough to reject loosely-stacked
# callouts; loose enough to absorb anti-aliasing jitter.
_STRIPE_X_TOL = 2.0

# Maximum vertical gap (PDF points) between consecutive stripes for them
# to be considered edge-to-edge. A small positive value tolerates
# rounding noise but rejects zebra striping, which alternates fill and
# white rows with multi-point gaps.
_STRIPE_GAP_TOL = 1.0

# Maximum per-channel absolute difference between fill colors for two
# rects to belong to the same stripe cluster.
_STRIPE_COLOR_TOL = 0.02

# Inset (PDF points) from the cluster bbox edges within which a
# horizontal or vertical ``page.line`` is considered an INTERNAL rule
# (i.e. real table structure) rather than the frame's own border. Rules
# strictly inside disqualify the cluster from being treated as a code
# frame.
_STRIPE_INTERIOR_INSET = 1.5

# A page.line must be at least this wide (for horizontal rules) or tall
# (for vertical rules) to count as a real structural divider. Filters
# tiny stray segments without affecting real table rules.
_STRIPE_MIN_RULE_DIM = 10.0

# Substrings (case-insensitive) that strongly indicate a monospace font
# in a PDF font name. Subset prefixes such as ``RZDOWE+FiraMono-Regular``
# are handled by substring match. Not exhaustive -- the width-uniformity
# fallback covers fonts whose subset names obscure their identity.
_MONOSPACE_FONT_NAME_HINTS = (
    "mono", "courier", "consolas", "menlo", "monaco", "cascadia",
    "jetbrains", "inconsolata", "sourcecode", "typewriter", "fixedsys",
)

# Fraction of chars whose font name must match a monospace hint before
# the region is judged monospace by name. Below this, the width-CV
# fallback runs.
_STRIPE_MONO_NAME_FRACTION = 0.8

# Coefficient of variation (std / mean) of char advance widths below
# which a region's text is judged uniform-width and therefore monospace.
# Set conservatively -- proportional fonts typically exceed 0.25.
_STRIPE_MONO_WIDTH_CV = 0.15

# Minimum char count inside a stripe region before the monospace test
# returns a meaningful answer. Below this, the helper conservatively
# returns False and leaves the TABLE classification untouched.
_STRIPE_MONO_MIN_CHARS = 20

# Minimum fraction of a TABLE candidate's bbox that must lie inside a
# stripe-frame region for the candidate to be suppressed. High enough
# that a real table merely abutting a code frame is not affected.
_STRIPE_TABLE_OVERLAP_RATIO = 0.8


def _is_monospace_font_name(name: Optional[str]) -> bool:
    if not name:
        return False
    lower = name.lower()
    return any(h in lower for h in _MONOSPACE_FONT_NAME_HINTS)


def _region_is_predominantly_monospace(
    page,
    region: Tuple[float, float, float, float],
) -> bool:
    """True when text inside ``region`` is overwhelmingly monospace.

    Uses font-name substring match as the primary signal and falls back
    to a width-uniformity (CV) test for PDFs whose embedded font subsets
    have anonymised names. Either passing condition returns True; both
    failing -- or insufficient content -- returns False so callers leave
    the existing classification untouched when uncertain.
    """
    try:
        chars = page.chars or []
    except Exception:
        return False
    rx0, ry0, rx1, ry1 = region
    inside: List[Dict[str, Any]] = []
    for c in chars:
        try:
            cx0 = float(c["x0"]); cx1 = float(c["x1"])
            ct = float(c["top"]); cb = float(c["bottom"])
        except (KeyError, ValueError, TypeError):
            continue
        if (cx0 >= rx0 - 1 and cx1 <= rx1 + 1
                and ct >= ry0 - 1 and cb <= ry1 + 1):
            inside.append(c)
    if len(inside) < _STRIPE_MONO_MIN_CHARS:
        return False

    mono_named = sum(
        1 for c in inside if _is_monospace_font_name(c.get("fontname"))
    )
    if mono_named >= _STRIPE_MONO_NAME_FRACTION * len(inside):
        return True

    widths: List[float] = []
    for c in inside:
        text = (c.get("text") or "").strip()
        if not text:
            continue
        try:
            w = float(c["x1"]) - float(c["x0"])
        except (KeyError, ValueError, TypeError):
            continue
        if w > 0:
            widths.append(w)
    if len(widths) < _STRIPE_MONO_MIN_CHARS:
        return False
    mean = sum(widths) / len(widths)
    if mean <= 0:
        return False
    var = sum((w - mean) ** 2 for w in widths) / len(widths)
    std = var ** 0.5
    return (std / mean) < _STRIPE_MONO_WIDTH_CV


def _detect_uniform_fill_stripe_regions(
    page,
) -> List[Tuple[float, float, float, float]]:
    """Identify code-block striped-frame regions to exempt from table detection.

    Returns one bbox per detected cluster. A cluster qualifies only when
    all three gates documented at the top of this section pass:
    structural stripe geometry, absence of internal rules, and
    predominantly monospace content.
    """
    try:
        rects = list(page.rects or [])
    except Exception:
        return []

    candidates: List[
        Tuple[float, float, float, float, Tuple[float, ...]]
    ] = []
    for rc in rects:
        try:
            x0 = float(rc["x0"]); x1 = float(rc["x1"])
            y0 = float(rc["top"]); y1 = float(rc["bottom"])
        except (KeyError, ValueError, TypeError):
            continue
        if x1 - x0 < 20.0 or y1 - y0 < 1.0:
            continue
        if not rc.get("fill"):
            continue
        fill = rc.get("non_stroking_color")
        if fill is None:
            continue
        if isinstance(fill, (int, float)):
            color: Tuple[float, ...] = (float(fill),)
        else:
            try:
                color = tuple(float(c) for c in fill)
            except (TypeError, ValueError):
                continue
        candidates.append((x0, y0, x1, y1, color))

    if len(candidates) < _STRIPE_MIN_COUNT:
        return []

    buckets: Dict[
        Tuple[int, int, Tuple[int, ...]],
        List[Tuple[float, float, float, float]],
    ] = {}
    for x0, y0, x1, y1, color in candidates:
        key = (
            int(round(x0 / _STRIPE_X_TOL)),
            int(round(x1 / _STRIPE_X_TOL)),
            tuple(int(round(c / _STRIPE_COLOR_TOL)) for c in color),
        )
        buckets.setdefault(key, []).append((x0, y0, x1, y1))

    raw_clusters: List[Tuple[float, float, float, float]] = []
    for entries in buckets.values():
        if len(entries) < _STRIPE_MIN_COUNT:
            continue
        entries.sort(key=lambda e: e[1])
        run: List[Tuple[float, float, float, float]] = [entries[0]]
        for cur in entries[1:]:
            prev = run[-1]
            if cur[1] - prev[3] <= _STRIPE_GAP_TOL:
                run.append(cur)
            else:
                if len(run) >= _STRIPE_MIN_COUNT:
                    raw_clusters.append((
                        min(r[0] for r in run),
                        min(r[1] for r in run),
                        max(r[2] for r in run),
                        max(r[3] for r in run),
                    ))
                run = [cur]
        if len(run) >= _STRIPE_MIN_COUNT:
            raw_clusters.append((
                min(r[0] for r in run),
                min(r[1] for r in run),
                max(r[2] for r in run),
                max(r[3] for r in run),
            ))

    if not raw_clusters:
        return []

    try:
        lines = list(page.lines or [])
    except Exception:
        lines = []

    def _has_internal_rule(region: Tuple[float, float, float, float]) -> bool:
        rx0, ry0, rx1, ry1 = region
        for ln in lines:
            try:
                lx0 = float(ln["x0"]); lx1 = float(ln["x1"])
                ly0 = float(ln["top"]); ly1 = float(ln["bottom"])
            except (KeyError, ValueError, TypeError):
                continue
            lw = lx1 - lx0
            lh = ly1 - ly0
            # Internal vertical rule (column divider).
            if lw <= 1.0 and lh >= _STRIPE_MIN_RULE_DIM:
                vx = (lx0 + lx1) / 2.0
                if (rx0 + _STRIPE_INTERIOR_INSET <= vx
                        <= rx1 - _STRIPE_INTERIOR_INSET
                        and ly0 <= ry1 + 1 and ly1 >= ry0 - 1):
                    return True
            # Internal horizontal rule (row divider away from frame top/bottom).
            if lh <= 1.0 and lw >= _STRIPE_MIN_RULE_DIM:
                hy = (ly0 + ly1) / 2.0
                if (ry0 + _STRIPE_INTERIOR_INSET <= hy
                        <= ry1 - _STRIPE_INTERIOR_INSET
                        and lx0 <= rx1 + 1 and lx1 >= rx0 - 1):
                    return True
        return False

    return [
        r for r in raw_clusters
        if not _has_internal_rule(r)
        and _region_is_predominantly_monospace(page, r)
    ]


# --------------------------------------------------------------------------- #
# Step 3: Tables (unchanged from baseline)
# --------------------------------------------------------------------------- #

def _detect_tables(
    page,
    page_w: float,
    page_h: float,
    all_words: List[Dict[str, Any]],
    stripe_frames: Optional[List[Tuple[float, float, float, float]]] = None,
) -> List[LayoutRegion]:
    regions: List[LayoutRegion] = []

    image_bboxes: List[Tuple[float, float, float, float]] = []
    try:
        for im in (page.images or []):
            try:
                ib = (
                    float(im["x0"]), float(im["top"]),
                    float(im["x1"]), float(im["bottom"]),
                )
            except (KeyError, ValueError, TypeError):
                continue
            if not _valid_bbox(ib):
                continue
            iw = ib[2] - ib[0]
            ih = ib[3] - ib[1]
            if iw < 20 or ih < 20:
                continue
            if iw >= 0.9 * page_w and ih >= 0.9 * page_h:
                continue
            image_bboxes.append(ib)
    except Exception:
        pass

    # Striped-fill code-frame regions; see helper docs. Computed at the
    # caller and threaded in so the same set drives both this detector
    # and ``_segment_vector_blocks``. ``None`` means the caller hasn't
    # opted in (back-compat) -- compute it locally in that case.
    if stripe_frames is None:
        stripe_frames = _detect_uniform_fill_stripe_regions(page)

    def _inside_stripe_frame(
        bbox: Tuple[float, float, float, float],
    ) -> bool:
        if not stripe_frames:
            return False
        return any(
            _overlap_ratio(bbox, sf) >= _STRIPE_TABLE_OVERLAP_RATIO
            for sf in stripe_frames
        )

    try:
        tables = page.find_tables()
    except Exception:
        tables = []

    pp_candidates: List[
        Tuple[Tuple[float, float, float, float], Optional[List[List[Optional[str]]]]]
    ] = []
    known_spans: dict[int, tuple[list[Optional[str]], tuple[float, float]]] = {}
    for t in tables:
        try:
            bbox = tuple(float(v) for v in t.bbox)
        except Exception:
            continue
        if not _valid_bbox(bbox):
            continue
        try:
            band, body = _table_grid_and_band(t)
            grid = [*band, *body]
            _remember_row_spans(known_spans, grid, _table_row_spans(t, len(band)))
        except Exception:
            band, body, grid = [], None, None
        pieces = []
        if body and len(body) == len(t.rows):
            try:
                pieces = _split_stacked_table(t, body, band)
            except Exception:
                pieces = []
        if len(pieces) > 1:
            pp_candidates.extend(pieces)
        else:
            pp_candidates.append((bbox, grid))

    pp_candidates = _merge_row_tables(pp_candidates, page, page_w, page_h)

    for bbox, grid in pp_candidates:
        if _inside_stripe_frame(bbox):
            continue
        grid = _rescue_columns_if_single(page, bbox, grid, page_w, page_h)
        if not _is_plausible_table(bbox, grid, page_w, page_h, image_bboxes):
            continue
        clean_grid, spans = _trim_with_spans(grid, _known_row_spans(known_spans, grid))
        text = _grid_to_text(clean_grid) if clean_grid else _safe_text_in_bbox(page, bbox)
        regions.append(LayoutRegion(
            type=LayoutRegionType.TABLE,
            bbox=bbox,
            text=text,
            table_grid=clean_grid,
            table_row_spans=spans,
        ))

    vec_boxes = _detect_table_boxes_from_vectors(page, page_w, page_h)
    for box in vec_boxes:
        if _inside_stripe_frame(box):
            continue
        if any(_iou(box, r.bbox) > 0.3 for r in regions):
            continue
        if any(_overlap_ratio(box, ib) > 0.5 for ib in image_bboxes):
            continue
        n_words = sum(1 for w in all_words if _word_center_in_bbox(w, box))
        if n_words < 4:
            continue
        try:
            sub = page.within_bbox(_clamp_bbox(box, page_w, page_h))
            grid, spans = _extract_table_and_spans(sub)
        except Exception:
            grid = spans = None
        if not _is_plausible_table(box, grid, page_w, page_h, image_bboxes):
            continue
        clean_grid, spans = _trim_with_spans(grid, spans)
        text = _grid_to_text(clean_grid) if clean_grid else _safe_text_in_bbox(page, box)
        regions.append(LayoutRegion(
            type=LayoutRegionType.TABLE,
            bbox=box,
            text=text,
            table_grid=clean_grid,
            table_row_spans=spans,
        ))

    n_hor_rules = 0
    try:
        for ln in (page.lines or []):
            try:
                lw = float(ln["x1"]) - float(ln["x0"])
                lh = float(ln["bottom"]) - float(ln["top"])
            except (KeyError, ValueError, TypeError):
                continue
            if lh < 2.0 and lw > 10.0:
                n_hor_rules += 1
    except Exception:
        pass

    try:
        # Rules are often drawn as thin filled rects, which page.lines misses.
        n_hor_edges = sum(
            1 for e in page.horizontal_edges
            if float(e["x1"]) - float(e["x0"]) > 10.0
        )
    except Exception:
        n_hor_edges = n_hor_rules
    if n_hor_edges >= _RULED_ROWS_MIN_RULES:
        regions.extend(_detect_ruled_row_tables(
            page, page_w, page_h, regions, image_bboxes, _inside_stripe_frame,
        ))

    # Borderless detection is a last-resort fallback for pages where
    # pdfplumber's primary table detection found NO candidates at all.
    # The earlier gate of ``not regions`` was too permissive: it fired
    # whenever pdfplumber DID find candidates but they were all rejected
    # by ``_is_plausible_table`` (e.g. legitimate single-column "value
    # list" tables). On rule-heavy pages with several such small tables
    # the fallback then synthesised page-wide bogus tables by chaining
    # prose rows that mention numbers with the real table rows.
    #
    # Gating on the raw upstream candidate lists preserves the original
    # intent (recover tables that pdfplumber missed entirely) while
    # cleanly avoiding that regression: if any upstream path produced a
    # candidate -- plausible or not -- it is evidence of structured
    # tables on the page and we trust those paths over the heuristic.
    if (
        n_hor_rules >= 20
        and not pp_candidates
        and not vec_boxes
    ):
        borderless = _detect_borderless_tables(
            page, page_w, page_h, all_words, image_bboxes,
        )
        regions.extend(
            b for b in borderless
            if not any(_overlap_ratio(b.bbox, r.bbox) > 0.5 for r in regions)
        )

    return regions


# Tables ruled only horizontally (top/header/bottom rules, no column lines)
# are invisible to the lines strategy; columns come from text alignment.
_RULED_ROWS_MIN_RULES = 2
_RULED_ROWS_SETTINGS = {
    "vertical_strategy": "text",
    "horizontal_strategy": "lines",
    "intersection_tolerance": 5,
}
# Median words per filled cell above which a candidate is prose that text
# alignment split into columns, not a table.
_RULED_ROWS_MAX_CELL_WORDS = 6
_RULED_ROWS_MIN_ROWS = 3
# A row is prose (a caption or footnote between stacked tables) when its lines
# run across this share of the table with only word spacing (gaps up to this
# multiple of the line height); table rows have column gaps.
_PROSE_ROW_MIN_SPAN = 0.5
_PROSE_ROW_MAX_GAP = 1.0


def _split_stacked_table(
    table: "Table",
    grid: list[list[str | None]],
    band: Sequence[list[str | None]] = (),
) -> list[Any]:
    """Split a find_tables candidate at prose rows and wide vertical gaps.

    With columns taken from text alignment, every horizontal rule on the page
    joins one grid, so tables stacked down a page come back as a single
    candidate, with the captions and footnotes between them read as rows.

    ``grid`` has one row per ``table.rows`` entry; ``band`` (the header rows
    taken out of row 0) goes above row 0 in the piece that holds it.
    """
    rows = list(table.rows)
    heights = sorted(r.bbox[3] - r.bbox[1] for r in rows) or [0.0]
    max_gap = 2.0 * heights[len(heights) // 2]
    width = max(1.0, table.bbox[2] - table.bbox[0])

    def _is_prose_row(row: "Row") -> bool:
        try:
            words = _crop(table.page, row.bbox).extract_words()
        except Exception:
            return False
        lines, _ = _group_words_into_lines(words)
        prose = total = 0
        for line in lines:
            n = sum(len(w["text"]) for w in line)
            total += n
            ln = sorted(line, key=lambda w: float(w["x0"]))
            size = float(ln[0]["bottom"]) - float(ln[0]["top"])
            gaps = [float(b["x0"]) - float(a["x1"]) for a, b in zip(ln, ln[1:])]
            spans = float(ln[-1]["x1"]) - float(ln[0]["x0"]) >= _PROSE_ROW_MIN_SPAN * width
            if spans and len(ln) >= 4 and max(gaps) <= _PROSE_ROW_MAX_GAP * size:
                prose += n
        return total > 0 and prose >= 0.5 * total

    groups: list[list[int]] = [[]]
    for i, row in enumerate(rows):
        if _is_prose_row(row):
            groups.append([])
            continue
        if groups[-1] and row.bbox[1] - rows[groups[-1][-1]].bbox[3] > max_gap:
            groups.append([])
        groups[-1].append(i)
    out = []
    for g in groups:
        if not g:
            continue
        x0 = min(rows[i].bbox[0] for i in g)
        x1 = max(rows[i].bbox[2] for i in g)
        head = list(band) if g[0] == 0 else []
        out.append(((x0, rows[g[0]].bbox[1], x1, rows[g[-1]].bbox[3]), head + [grid[i] for i in g]))
    return out


def _detect_ruled_row_tables(
    page: "Page",
    page_w: float,
    page_h: float,
    existing: list[LayoutRegion],
    image_bboxes: list[tuple[float, float, float, float]],
    inside_stripe_frame: Callable[[tuple[float, float, float, float]], bool],
) -> list[LayoutRegion]:
    try:
        tables = page.find_tables(_RULED_ROWS_SETTINGS)
    except Exception:
        return []
    out: list[LayoutRegion] = []
    pieces: list[tuple[tuple[float, float, float, float], list[list[Optional[str]]]]] = []
    known_spans: dict[int, tuple[list[Optional[str]], tuple[float, float]]] = {}
    for t in tables:
        try:
            band, body = _table_grid_and_band(t)
            _remember_row_spans(known_spans, [*band, *body], _table_row_spans(t, len(band)))
            pieces.extend(_split_stacked_table(t, body, band))
        except Exception:
            continue
    for bbox, grid in pieces:
        if not _valid_bbox(bbox) or inside_stripe_frame(bbox):
            continue
        if any(
            _iou(bbox, r.bbox) > 0.3 or _overlap_ratio(bbox, r.bbox) > 0.5
            or _overlap_ratio(r.bbox, bbox) > 0.5
            for r in existing + out
        ):
            continue
        if not _is_plausible_table(bbox, grid, page_w, page_h, image_bboxes):
            continue
        clean, spans = _trim_with_spans(grid, _known_row_spans(known_spans, grid))
        if len(clean) < _RULED_ROWS_MIN_ROWS:
            continue
        cell_words = sorted(len(c.split()) for row in clean for c in row if c and c.strip())
        if not cell_words or cell_words[len(cell_words) // 2] > _RULED_ROWS_MAX_CELL_WORDS:
            continue
        out.append(LayoutRegion(
            type=LayoutRegionType.TABLE,
            bbox=bbox,
            text=_grid_to_text(clean),
            table_grid=clean,
            table_row_spans=spans,
        ))
    return out


# Unruled tables no find_tables strategy reports: runs of lines whose words
# break into aligned columns. A column break is a gap wider than this many
# character heights; a column is a segment start shared by enough lines.
_ALIGNED_GAP_CHAR_HEIGHTS = 1.5
_ALIGNED_COL_SNAP = 6.0
_ALIGNED_MIN_LINES = 3
_ALIGNED_MIN_COLS = 3
_ALIGNED_MIN_SPLIT_SHARE = 0.5
_ALIGNED_MAX_SEG_WORDS = 6
# Lines further apart than this many line heights start a new block.
_ALIGNED_MAX_LINE_GAP = 2.5
_ALIGNED_SETTINGS = {"vertical_strategy": "text", "horizontal_strategy": "text"}


def _line_segments(ln: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """The words of one line, split at every gap wider than ``_ALIGNED_GAP_CHAR_HEIGHTS`` character heights."""
    ln = sorted(ln, key=lambda w: float(w["x0"]))
    h = sorted(float(w["bottom"]) - float(w["top"]) for w in ln)[len(ln) // 2]
    segs = [[ln[0]]]
    for a, b in zip(ln, ln[1:]):
        if float(b["x0"]) - float(a["x1"]) > _ALIGNED_GAP_CHAR_HEIGHTS * h:
            segs.append([])
        segs[-1].append(b)
    return segs


def _aligned_blocks(words: list[dict[str, Any]]) -> Iterator[list[dict[str, Any]]]:
    """Yield word lists of line runs that read as an unruled table."""
    bands: list[list[dict[str, Any]]] = []
    for w in sorted(words, key=lambda w: (float(w["top"]), float(w["x0"]))):
        if bands and abs(float(bands[-1][0]["top"]) - float(w["top"])) < 3.0:
            bands[-1].append(w)
        else:
            bands.append([w])

    def _is_table(lines: list[list[dict[str, Any]]]) -> bool:
        if len(lines) < _ALIGNED_MIN_LINES:
            return False
        segs = [_line_segments(ln) for ln in lines]
        if sum(len(s) > 1 for s in segs) < _ALIGNED_MIN_SPLIT_SHARE * len(lines):
            return False
        def _edges(x_of: Callable[[dict[str, Any]], float]) -> int:
            votes: Counter = Counter()
            for ss in segs:
                votes.update({round(x_of(s) / _ALIGNED_COL_SNAP) for s in ss})
            # Neighbouring buckets are one edge (ragged digits, e.g. "9" vs "10").
            runs: list[int] = []
            prev = None
            for b in sorted(votes):
                if prev is not None and b == prev + 1:
                    runs[-1] += votes[b]
                else:
                    runs.append(votes[b])
                prev = b
            return sum(1 for c in runs if c >= max(3, 0.3 * len(lines)))

        # Text columns share a left edge, number columns a right edge (Nurminen).
        # Counted per edge type: justified two-column prose has two of each.
        cols = max(_edges(lambda s: float(s[0]["x0"])), _edges(lambda s: float(s[-1]["x1"])))
        sizes = sorted(len(s) for ss in segs for s in ss)
        return cols >= _ALIGNED_MIN_COLS and sizes[len(sizes) // 2] <= _ALIGNED_MAX_SEG_WORDS

    block: list[list[dict[str, Any]]] = []

    def _flush() -> Iterator[list[dict[str, Any]]]:
        # Prose lines above or below the table join its block; trim them.
        lines = list(block)
        while lines and len(_line_segments(lines[0])) < 2:
            lines.pop(0)
        while lines and len(_line_segments(lines[-1])) < 2:
            lines.pop()
        if _is_table(lines):
            yield [w for ln in lines for w in ln]

    for ln in bands:
        if block:
            prev = block[-1]
            h = max(1.0, float(prev[0]["bottom"]) - float(prev[0]["top"]))
            if float(ln[0]["top"]) - float(prev[0]["bottom"]) > _ALIGNED_MAX_LINE_GAP * h:
                yield from _flush()
                block = []
        block.append(ln)
    if block:
        yield from _flush()


def _aligned_candidates(words: list[dict[str, Any]], gutter_x: float | None) -> list[list[dict[str, Any]]]:
    """Word lists that read as unruled tables. On a two-column page each column is searched alone, so two body columns
    never read as one table; a block that crosses the gutter is kept whole only when it reads as a table on both sides,
    because split at the gutter a three-column table leaves two sides too narrow to be tables."""
    if gutter_x is None:
        return list(_aligned_blocks(words))
    left = [w for w in words if (float(w["x0"]) + float(w["x1"])) / 2 < gutter_x]
    right = [w for w in words if (float(w["x0"]) + float(w["x1"])) / 2 >= gutter_x]
    spanning = [b for b in _aligned_blocks(words) if _table_on_both_sides(b, gutter_x)]
    taken = {id(w) for b in spanning for w in b}
    local = [b for side in (left, right) for b in _aligned_blocks(side) if not any(id(w) in taken for w in b)]
    return spanning + local


def _table_on_both_sides(block: list[dict[str, Any]], gutter_x: float) -> bool:
    """Most of the block's lines hold words on both sides of the gutter, and on each side the line pieces are table
    cells (at most ``_ALIGNED_MAX_SEG_WORDS`` words each), not lines of prose."""
    lines: list[list[dict[str, Any]]] = []
    for w in sorted(block, key=lambda w: (float(w["top"]), float(w["x0"]))):
        if lines and abs(float(lines[-1][0]["top"]) - float(w["top"])) < 3.0:
            lines[-1].append(w)
        else:
            lines.append([w])
    halves = [
        ([w for w in ln if (float(w["x0"]) + float(w["x1"])) / 2 < gutter_x],
         [w for w in ln if (float(w["x0"]) + float(w["x1"])) / 2 >= gutter_x])
        for ln in lines
    ]
    # Counted per line, not per side: a table that ends in one column where another starts in the other column gives
    # each side its share of the lines, but no line crosses the gutter.
    if sum(1 for a, b in halves if a and b) < max(_ALIGNED_MIN_LINES, _ALIGNED_MIN_SPLIT_SHARE * len(lines)):
        return False
    for side in (0, 1):
        pieces = [h[side] for h in halves if h[side]]
        sizes = sorted(len(s) for p in pieces for s in _line_segments(p))
        if sizes[len(sizes) // 2] > _ALIGNED_MAX_SEG_WORDS:
            return False
    return True


def _detect_aligned_tables(
    page: "Page",
    page_w: float,
    page_h: float,
    all_words: list[dict[str, Any]],
    existing: list[LayoutRegion],
    gutter_x: Optional[float] = None,
) -> list[LayoutRegion]:
    free = [
        w for w in all_words
        if str(w.get("fontname", "")) != "_synthetic_bullet"
        and not any(_word_center_in_bbox(w, r.bbox) for r in existing)
    ]
    image_bboxes = [r.bbox for r in existing if r.type == LayoutRegionType.IMAGE]
    taken = [r.bbox for r in existing]
    text_boxes = [r.bbox for r in existing if r.type == LayoutRegionType.TEXT]
    # Words of a TEXT region are read by the text pass, which skips every word inside a table's bbox; a candidate
    # enclosing them would drop them from the page, and the lossy-table check misses a few words among many cells.
    held = [w for w in all_words if any(_word_center_in_bbox(w, b) for b in text_boxes)]

    def free_char(obj: dict[str, Any]) -> bool:
        # a candidate's bbox can enclose a region whose words were left out: its characters stay out of the grid too
        return obj.get("object_type") != "char" or not any(_word_center_in_bbox(obj, b) for b in taken)

    out: list[LayoutRegion] = []
    for candidate in _aligned_candidates(free, gutter_x):
        for words in _split_around_held_words(candidate, held):
            region = _aligned_region(page, page_w, page_h, words, taken, image_bboxes, free_char)
            if region is not None:
                out.append(region)
    return out


def _words_bbox(words: list[dict[str, Any]]) -> tuple[float, float, float, float]:
    return (
        min(float(w["x0"]) for w in words), min(float(w["top"]) for w in words),
        max(float(w["x1"]) for w in words), max(float(w["bottom"]) for w in words),
    )


def _split_around_held_words(
    words: list[dict[str, Any]], held: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """*words* cut into the runs above, between and below the centres of the *held* words inside their bbox, so no
    run's bbox holds one; a word across a cut is in no run, nor inside one's bbox. *words* whole when its bbox holds
    none."""
    def centre(w: dict[str, Any]) -> float:
        return (float(w["top"]) + float(w["bottom"])) / 2

    bbox = _words_bbox(words)
    cuts = {centre(w) for w in held if _word_center_in_bbox(w, bbox)}
    if not cuts:
        return [words]
    while True:
        ordered = sorted(cuts)
        runs: list[list[dict[str, Any]]] = [[] for _ in range(len(ordered) + 1)]
        left_out: list[dict[str, Any]] = []
        for w in words:
            t, b = float(w["top"]), float(w["bottom"])
            if any(t <= c <= b for c in ordered):
                left_out.append(w)
            else:
                runs[sum(1 for c in ordered if c < t)].append(w)
        runs = [r for r in runs if r]
        # a left-out word whose centre a run's bbox holds would be in neither the grid nor the text: cut there too
        more = {centre(w) for w in left_out if any(_word_center_in_bbox(w, _words_bbox(r)) for r in runs)} - cuts
        if not more:
            return runs
        cuts |= more


def _aligned_region(
    page: "Page",
    page_w: float,
    page_h: float,
    words: list[dict[str, Any]],
    taken: list[tuple[float, float, float, float]],
    image_bboxes: list[tuple[float, float, float, float]],
    free_char: Callable[[dict[str, Any]], bool],
) -> LayoutRegion | None:
    """The unruled table *words* read as, or None when its grid is not one."""
    bbox = _words_bbox(words)
    try:
        sub = page.within_bbox(_clamp_bbox(bbox, page_w, page_h))
        if any(b[0] < bbox[2] and b[2] > bbox[0] and b[1] < bbox[3] and b[3] > bbox[1] for b in taken):
            sub = sub.filter(free_char)
        grid, spans = _extract_table_and_spans(sub, _ALIGNED_SETTINGS)
    except Exception:
        return None
    clean, spans = _trim_with_spans(grid, spans)
    if not clean or len(clean) < _ALIGNED_MIN_LINES or len(clean[0]) < 2:
        return None
    if _grid_char_coverage(clean, words) < _GRID_MIN_WORD_COVERAGE:
        return None
    if not _is_plausible_table(bbox, clean, page_w, page_h, image_bboxes):
        return None
    return LayoutRegion(
        type=LayoutRegionType.TABLE, bbox=bbox,
        text=_grid_to_text(clean), table_grid=clean, table_row_spans=spans,
    )


def _boxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    """Same table: IoU above 0.2, or either holds half of the other."""
    return _iou(a, b) > 0.2 or max(_overlap_ratio(a, b), _overlap_ratio(b, a)) > 0.5


# A column separator is an x-run at least this wide (pt) that at most this share
# of the rows put ink on (headers and spanning cells may cross it).
_PROJ_MIN_GAP = 4.0
_PROJ_MAX_CROSSING = 0.15


def _grid_by_projection(words: list[dict[str, Any]]) -> Optional[list[list[str]]]:
    """Grid that keeps every word: rows are text lines, columns are split at
    vertical whitespace channels most rows share."""
    return _grid_and_spans_by_projection(words)[0]


def _grid_and_spans_by_projection(
    words: list[dict[str, Any]],
) -> tuple[Optional[list[list[str]]], Optional[list[tuple[float, float]]]]:
    """``_grid_by_projection`` and the (top, bottom) of each of its rows."""
    if not words:
        return None, None
    rows: list[list[dict[str, Any]]] = []
    for w in sorted(words, key=lambda w: (float(w["top"]) + float(w["bottom"])) / 2):
        cy = (float(w["top"]) + float(w["bottom"])) / 2
        if rows and cy - (float(rows[-1][0]["top"]) + float(rows[-1][0]["bottom"])) / 2 < 0.5 * (
            float(rows[-1][0]["bottom"]) - float(rows[-1][0]["top"])
        ):
            rows[-1].append(w)
        else:
            rows.append([w])
    x0 = int(min(float(w["x0"]) for w in words))
    ink = np.zeros(int(max(float(w["x1"]) for w in words)) - x0 + 2, dtype=np.int32)
    for row in rows:
        hit = np.zeros_like(ink, dtype=bool)
        for w in row:
            hit[int(float(w["x0"])) - x0: int(float(w["x1"])) - x0 + 1] = True
        ink += hit
    # One spanning row (a header) may cross a separator once there are body rows.
    free = ink <= max(1 if len(rows) >= 3 else 0, _PROJ_MAX_CROSSING * len(rows))
    cuts, start = [], None
    for i, f in enumerate(free):
        if f and start is None:
            start = i
        elif not f and start is not None:
            if i - start >= _PROJ_MIN_GAP and start > 0:
                cuts.append(x0 + (start + i) / 2)
            start = None
    grid = []
    for row in rows:
        cells = [[] for _ in range(len(cuts) + 1)]
        for w in sorted(row, key=lambda w: float(w["x0"])):
            cx = (float(w["x0"]) + float(w["x1"])) / 2
            cells[sum(1 for c in cuts if cx > c)].append(str(w["text"]))
        grid.append([" ".join(c) for c in cells])
    spans = [
        (min(float(w["top"]) for w in row), max(float(w["bottom"]) for w in row)) for row in rows
    ]
    return grid, spans


def _detect_model_boxes(
    page: "Page", pdf_path: str | None = None, raster_cache: Optional[DocumentRasterCache] = None,
) -> Optional[dict[str, list[Any]]]:
    """Layout-model table and picture boxes (page fractions), or None without a model."""
    from app.modules.parsers.pdf.table_detector import detect_layout_boxes

    try:
        # A 72 DPI render, much cheaper than the shared _DPI raster. It goes
        # through the raster pool: pdfium is not thread-safe, and concurrent
        # in-thread renders corrupt it for the life of the process. Without a
        # cache each page reopens the whole PDF in the worker, which is
        # quadratic in its length (a 1,216-page PDF: 205 s -> 656 s).
        if raster_cache is not None and raster_cache._num_pages:
            return _batched_model_boxes(int(getattr(page, "page_number", 1)), raster_cache)
        img, _ = _rasterize_page(page, MODEL_DPI, pdf_path=pdf_path, raster_cache=raster_cache)
        return detect_layout_boxes(img)
    except Exception as e:
        logger.warning("Page render for the table model failed, using rule-based tables: %s", error_text(e))
        return None


_MODEL_AGREES_IOU = 0.9
# A table is ruled when the page draws at least this many distinct vertical
# rules in it (left, between and right edge of a two-column grid). Tables ruled
# only horizontally get their columns from text alignment, which the model's
# re-extraction does better.
_RULED_MIN_VERTICAL_RULES = 3
_RULED_MIN_VERTICAL_LEN = 10.0
# pdfplumber's default snap distance for table edges: vertical edges closer than this are one rule.
_RULE_SNAP = 3.0


def _vertical_rule_count(page: "Page", bbox: tuple[float, float, float, float]) -> int:
    """Distinct vertical rules the page draws in ``bbox``. A filled rectangle yields an edge on
    each side; edges closer than the table finder's snap distance are one rule."""
    try:
        xs = sorted(
            float(e["x0"])
            for e in page.vertical_edges
            if float(e["bottom"]) - float(e["top"]) >= _RULED_MIN_VERTICAL_LEN
            and bbox[0] - _RULE_TOLERANCE <= float(e["x0"]) <= bbox[2] + _RULE_TOLERANCE
            and float(e["top"]) < bbox[3] and float(e["bottom"]) > bbox[1]
        )
    except Exception:
        return 0
    return sum(1 for i, x in enumerate(xs) if i == 0 or x - xs[i - 1] > _RULE_SNAP)


def _has_vertical_rules(page: "Page", bbox: tuple[float, float, float, float]) -> bool:
    return _vertical_rule_count(page, bbox) >= _RULED_MIN_VERTICAL_RULES


def _is_ruled_grid(page: "Page", bbox: tuple[float, float, float, float], grid: list[list[Optional[str]]]) -> bool:
    """A grid is the table's ruled grid when the page draws at least three vertical
    rules in it and the grid has no more columns than those rules cut (a grid with
    more columns was cut by text positions: fragments)."""
    n = _vertical_rule_count(page, bbox)
    return n >= _RULED_MIN_VERTICAL_RULES and max(len(row) for row in grid) <= n - 1


def _region_bbox(
    own: Optional[tuple[float, float, float, float]],
    box: tuple[float, float, float, float],
    others: Optional[list[tuple[float, float, float, float]]] = None,
) -> tuple[float, float, float, float]:
    """The table region for a ruled grid: the grid's own bbox, reaching up to the
    box's top so that a caption line above the grid stays in the region.

    The region is re-extracted later from this box, and the grid's own outer rules
    (which stick out half their thickness) must fall inside it, so it is padded by
    the rule tolerance. Toward a neighbouring table the padding takes at most a third
    of the distance beyond the proximity merge gap: when both sides pad, the two
    regions are still farther apart than that gap, so two tables the merge would
    keep apart unpadded stay apart. ``others`` are the neighbours' unpadded published
    extents (``_unpadded_region_bbox``), not their model boxes: a model box inside its
    grid would overstate the distance."""
    if own is None:
        return box
    x0, y0, x1, y1 = _unpadded_region_bbox(own, box)
    pad = [_RULE_TOLERANCE, 0.0, _RULE_TOLERANCE, _RULE_TOLERANCE]  # left, top, right, bottom (top reaches the box)

    def room(d: float) -> float:
        return max(0.0, (d - _PROXIMITY_MERGE_GAP) / 3.0)

    for ox0, oy0, ox1, oy1 in others or []:
        v_overlap = ox0 < x1 and ox1 > x0
        h_overlap = oy0 < y1 and oy1 > y0
        if h_overlap and ox1 <= x0:
            pad[0] = min(pad[0], room(x0 - ox1))
        if h_overlap and ox0 >= x1:
            pad[2] = min(pad[2], room(ox0 - x1))
        if v_overlap and oy0 >= y1:
            pad[3] = min(pad[3], room(oy0 - y1))
    return (x0 - pad[0], y0 - pad[1], x1 + pad[2], y1 + pad[3])


def _unpadded_region_bbox(
    own: tuple[float, float, float, float] | None, box: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    """``_region_bbox`` before its padding: the grid's own bbox reaching up to the box's top, or the box."""
    if own is None:
        return box
    return own[0], min(own[1], box[1]), own[2], own[3]


def _may_hold_record_lines(grid: list[list[Optional[str]]]) -> bool:
    """True when the key (first non-empty) cell of a row has two or more text
    lines: ``split_band_records`` may split that row into records."""
    for row in grid:
        key = next((c for c in row if c and c.strip()), None)
        if key is not None and len(key.split("\n")) >= 2:
            return True
    return False


# The current batch of model boxes for each document's model raster cache.
_MODEL_BOXES: "weakref.WeakKeyDictionary[DocumentRasterCache, dict[int, Any]]" = weakref.WeakKeyDictionary()


def _batched_model_boxes(page_number: int, raster_cache: DocumentRasterCache) -> Optional[dict[str, list[Any]]]:
    """``page_number``'s model boxes, computed with the next MODEL_BATCH_PAGES - 1
    pages in one model call. Pages are parsed in order, so the rest are used next;
    a page that turns out not to need boxes (no words) costs its model run."""
    from app.modules.parsers.pdf.table_detector import detect_layout_boxes_batch

    batch = _MODEL_BOXES.setdefault(raster_cache, {})
    if page_number not in batch:
        numbers = range(page_number, min(page_number + MODEL_BATCH_PAGES - 1, raster_cache._num_pages) + 1)
        imgs: list[Any] = []
        for n in numbers:
            try:
                imgs.append(raster_cache.get(n)[0])
            except Exception:
                if n == page_number:
                    raise
                break  # a look-ahead page that fails to render ends the batch; it retries as its own page
        batch.clear()
        batch.update(zip(numbers, detect_layout_boxes_batch(imgs)))
    return batch[page_number]


# A model box is a group box when at least this much of two other boxes lies inside it.
_GROUP_PART_INSIDE = 0.9


def _without_group_boxes(items: list[Any], bbox_of: Callable[[Any], tuple[float, float, float, float]]) -> list[Any]:
    """``items`` without the group boxes, in their order: the model also boxes a whole group of stacked or
    side-by-side tables; keep the tables, not the group.

    A box is a group when two boxes inside it are its parts (it does not lie inside them), or lie apart (neither lies
    inside the other): one table can fill over 90% of its group, so the group lies inside it too, and only the other
    table, apart from it, shows the box is a group. heron has no NMS, so it reports one table several times, and each
    copy lies inside the others. Copies are neither parts nor apart, so a cluster of copies is never dropped whole."""
    boxes = [bbox_of(it) for it in items]

    def inside(o: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
        return _overlap_ratio(o, b) >= _GROUP_PART_INSIDE

    def is_group(i: int) -> bool:
        b = boxes[i]
        within = [o for j, o in enumerate(boxes) if j != i and inside(o, b)]
        if sum(1 for o in within if not inside(b, o)) >= 2:
            return True
        return any(not inside(o, p) and not inside(p, o) for o, p in combinations(within, 2))

    return [it for i, it in enumerate(items) if not is_group(i)]


def _prefer_model_tables(
    page: "Page",
    page_w: float,
    page_h: float,
    rule_tables: list[LayoutRegion],
    all_words: list[dict[str, Any]],
    boxes: list[Any],
) -> list[LayoutRegion]:
    """Learned table boxes win over the rule-based tables they overlap: the
    rules find tables by pdfplumber's line and text heuristics and often get the
    extent wrong, while the model sees the page. Rule tables the model doesn't
    cover stay; cells always come from the PDF text layer. A rule table with the
    model box's extent (IoU >= ``_MODEL_AGREES_IOU``) whose grid is the page's ruled
    grid, has no row that may hold several records and keeps the box's words is
    used as it is, its own bounds included: the rules already give the cells and
    the extent. Any other box is re-extracted."""
    if not boxes:
        return rule_tables
    boxes = _without_group_boxes(sorted(boxes, key=lambda b: -b[1]), lambda b: b[0])
    model: list[LayoutRegion] = []
    # A re-extracted ruled grid is padded once every region's extent is known (``_region_bbox``).
    own_of: dict[int, tuple[tuple[float, float, float, float], tuple[float, float, float, float]]] = {}
    for (fx0, fy0, fx1, fy1), _score in boxes:
        bbox = _clamp_bbox((fx0 * page_w, fy0 * page_h, fx1 * page_w, fy1 * page_h), page_w, page_h)
        if not _valid_bbox(bbox) or any(_boxes_overlap(bbox, m.bbox) for m in model):
            continue
        words = [w for w in all_words if _word_center_in_bbox(w, bbox)]
        agreed = next((
            r for r in rule_tables
            if r.table_grid and len(r.table_grid) >= 2 and max(len(row) for row in r.table_grid) >= 2
            and _iou(r.bbox, bbox) >= _MODEL_AGREES_IOU
            and _is_ruled_grid(page, r.bbox, r.table_grid)
            and not _may_hold_record_lines(r.table_grid)
            and _grid_char_coverage(r.table_grid, words) >= _GRID_MIN_WORD_COVERAGE
        ), None)
        if agreed is not None:
            model.append(agreed)
            continue
        grid, own_bbox, spans = _reextract_table(page, bbox, page_w, page_h)
        # A ruled grid was already checked against the words of its own table.
        if (not grid or max(len(r) for r in grid) < 2
                or (own_bbox is None and _grid_char_coverage(grid, words) < _GRID_MIN_WORD_COVERAGE)):
            # pdfplumber's finders cover only part of the box, or find one column
            # in an unruled table; split it by whitespace instead.
            grid, spans = _trim_with_spans(*_grid_and_spans_by_projection(words))
            own_bbox = None
        if not grid or len(grid) < 2 or max(len(r) for r in grid) < 2:
            continue
        region = LayoutRegion(
            type=LayoutRegionType.TABLE, bbox=_unpadded_region_bbox(own_bbox, bbox), text=_grid_to_text(grid),
            table_grid=grid, table_row_spans=spans,
        )
        if own_bbox is not None:
            own_of[id(region)] = (own_bbox, bbox)
        model.append(region)
    extents = [m.bbox for m in model]
    beside = [r.bbox for r in rule_tables if not any(_boxes_overlap(r.bbox, e) for e in extents)]
    for i, m in enumerate(model):
        if id(m) in own_of:
            own, box = own_of[id(m)]
            m.bbox = _region_bbox(own, box, extents[:i] + extents[i + 1:] + beside)
    kept = [r for r in rule_tables if not any(_boxes_overlap(r.bbox, m.bbox) for m in model)]
    return kept + model


def _apply_table_evidence(
    page: "Page",
    page_w: float,
    page_h: float,
    legacy: list[LayoutRegion],
    all_words: list[dict[str, Any]],
    boxes: list[Any],
    collector: "TableJobCollector | None" = None,
    page_index: int = 0,
    emitter: "TableEmitter | None" = None,
) -> tuple[list[LayoutRegion], list[tuple[float, float, float, float]]]:
    """``PDF_TABLE_EXTRACTION``: legacy (the default) returns ``legacy``; shadow computes and logs the
    ruled-table decisions and returns ``legacy``; evidence applies them (see ``table_reconcile``); hybrid applies them
    and then swaps in the table-structure model's grids where the emitter's ledger passes them (``table_hybrid_emit``).
    Returns the regions and the model boxes found not to be tables."""
    from app.modules.parsers.pdf import table_reconcile
    from app.utils.error_class import log_failure

    mode = table_reconcile.table_extraction_mode()
    if mode == "legacy" or not boxes:
        return legacy, []
    pixel = [
        _clamp_bbox((fx0 * page_w, fy0 * page_h, fx1 * page_w, fy1 * page_h), page_w, page_h)
        for (fx0, fy0, fx1, fy1), _score in sorted(boxes, key=lambda b: -b[1])
    ]
    pixel = [b for b in pixel if _valid_bbox(b)]
    pixel = _without_group_boxes(pixel, lambda b: b)
    kept: list[tuple[float, float, float, float]] = []
    for b in pixel:
        if not any(_boxes_overlap(b, k) for k in kept):
            kept.append(b)
    try:
        decisions = table_reconcile.reconcile(page, all_words, kept, legacy)
    except Exception as e:  # the evidence path never loses the legacy tables
        # a parser error can quote the page's text
        log_failure(logger, "table_evidence.failed", e, level=logging.WARNING, include_error_text=False)
        return legacy, []
    if mode == "shadow":
        logger.info(
            "table evidence (shadow): %s",
            [(d.kind, d.not_table or d.reason, len(d.tables)) for d in decisions],
        )
        if collector is not None:
            # Jobs for the structure model, spooled for the parent; the regions returned are the legacy ones, as before.
            try:
                evidence, _ = table_reconcile.apply(legacy, decisions)
            except Exception:
                evidence = None
            collector.collect_page(page_index, page_w, page_h, decisions, legacy, evidence, all_words, page)
        return legacy, []
    regions, suppressed = table_reconcile.apply(legacy, decisions)
    if mode == "hybrid" and emitter is not None:
        regions = emitter.swap_page(page_index, page, page_w, page_h, decisions, regions, all_words)
    return regions, suppressed


def _gate_pictures_outside(
    boxes: list[Any], images: list[LayoutRegion], page_w: float, page_h: float,
) -> list[Any]:
    """The gate's small picture boxes that do not overlap a rule-found image.

    On a page heron skipped, an icon box inside a larger figure would replace the
    figure in ``_prefer_model_pictures``; heron, which drew the whole figure, did
    not run there."""
    def inside(f: tuple[float, float, float, float]) -> bool:
        bbox = (f[0] * page_w, f[1] * page_h, f[2] * page_w, f[3] * page_h)
        return any(_boxes_overlap(bbox, r.bbox) for r in images)  # the test that removes r in _prefer_model_pictures
    return [b for b in boxes if not inside(b[0])]


def _gate_pictures_outside(
    boxes: list[Any], images: list[LayoutRegion], page_w: float, page_h: float,
) -> list[Any]:
    """The gate's small picture boxes that do not overlap a rule-found image.

    On a page heron skipped, an icon box inside a larger figure would replace the
    figure in ``_prefer_model_pictures``; heron, which drew the whole figure, did
    not run there."""
    def inside(f: tuple[float, float, float, float]) -> bool:
        bbox = (f[0] * page_w, f[1] * page_h, f[2] * page_w, f[3] * page_h)
        return any(_boxes_overlap(bbox, r.bbox) for r in images)  # the test that removes r in _prefer_model_pictures
    return [b for b in boxes if not inside(b[0])]


def _prefer_model_pictures(
    rule_images: list[LayoutRegion],
    tables: list[LayoutRegion],
    boxes: list[Any],
    page_w: float,
    page_h: float,
    table_boxes: list[Any] = (),
) -> tuple[list[LayoutRegion], list[LayoutRegion]]:
    """Learned picture boxes win over the rule-based images they overlap: the
    rules miss vector charts, mis-size figures and merge neighbouring ones. Rule
    images the model doesn't cover stay.

    A rule-based table lying inside a learned picture that the model did not also
    box as a table is a chart whose gridlines read as a grid; the picture replaces
    it (its labels stay searchable as the image's text). Returns (images, tables).
    """
    def points(f: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        return _clamp_bbox((f[0] * page_w, f[1] * page_h, f[2] * page_w, f[3] * page_h), page_w, page_h)

    model_tables = [points(f) for f, _score in table_boxes]

    def confirmed(t: LayoutRegion) -> bool:
        return any(_boxes_overlap(t.bbox, m) for m in model_tables)

    model: list[LayoutRegion] = []
    replaced: set = set()
    for f, _score in sorted(boxes, key=lambda b: -b[1]):
        bbox = points(f)
        if not _valid_bbox(bbox) or any(_boxes_overlap(bbox, r.bbox) for r in model):
            continue
        if any(_boxes_overlap(bbox, m) for m in model_tables):
            continue
        clashing = [t for t in tables if _boxes_overlap(bbox, t.bbox)]
        if any(confirmed(t) or _overlap_ratio(t.bbox, bbox) < 0.5 for t in clashing):
            continue
        replaced.update(id(t) for t in clashing)
        model.append(LayoutRegion(type=LayoutRegionType.IMAGE, bbox=bbox, from_model=True))
    kept = [r for r in rule_images if not any(_boxes_overlap(r.bbox, m.bbox) for m in model)]
    return kept + model, [t for t in tables if id(t) not in replaced]


# Characters closer than this (pt) are one word for cell assignment. Below a
# space at any common font size, so adjacent cells' values stay separate words.
_CELL_WORD_X_TOLERANCE = 1.0


# Each page's object boxes as arrays: a page's tables crop it once per row, and
# pdfplumber clips every object on the page for each crop.
_OBJECT_BOXES: "weakref.WeakKeyDictionary[Page, dict[str, tuple[list[dict[str, Any]], np.ndarray]]]" = (
    weakref.WeakKeyDictionary()
)


def _objects_near(
    page: "Page", kind: str, objs: list[dict[str, Any]], bbox: tuple[float, float, float, float],
) -> list[dict[str, Any]]:
    """The objects of ``page``'s ``kind`` list ``objs`` whose box meets ``bbox``, in their order.

    A superset of what pdfplumber's crop_to_bbox and within_bbox keep: both keep an
    object only when get_bbox_overlap finds an overlap, which needs these four
    inequalities to hold.
    """
    boxes = _OBJECT_BOXES.setdefault(page, {})
    cached = boxes.get(kind)
    if cached is None or cached[0] is not objs:
        arr = np.array([(o["x0"], o["top"], o["x1"], o["bottom"]) for o in objs], dtype=np.float64)
        cached = boxes[kind] = (objs, arr.reshape(-1, 4))
    b = cached[1]
    x0, top, x1, bottom = bbox
    near = (b[:, 0] <= x1) & (b[:, 2] >= x0) & (b[:, 1] <= bottom) & (b[:, 3] >= top)
    return [objs[i] for i in np.flatnonzero(near)]


class _NearCroppedPage(CroppedPage):
    """``page.crop(bbox, strict=False)`` with the same objects, found without clipping every object on the page."""

    @property
    def objects(self) -> dict[str, list[dict[str, Any]]]:
        if not hasattr(self, "_objects"):
            parent = self.parent_page
            self._objects = {
                k: self._crop_fn(_objects_near(parent, k, v, self.bbox)) for k, v in parent.objects.items()
            }
        return self._objects


def _crop(page: "Page", bbox: tuple[float, float, float, float]) -> "Page":
    return _NearCroppedPage(page, bbox, strict=False)


def _table_grid_by_words(
    table: "Table",
    region: Optional["Page"] = None,
    within: Optional[tuple[float, float, float, float]] = None,
    *,
    split_rows: bool = False,
    row_of: list[int] | None = None,
) -> list[list[Optional[str]]]:
    """``Table.extract()``, but with whole words assigned to the cell holding
    their centre, and the header lines of row 0 in rows of their own.

    See ``_table_grid_and_band``.
    """
    band, grid = _table_grid_and_band(table, region, within, split_rows=split_rows, row_of=row_of)
    if row_of is not None:
        # The header band is taken out of table row 0.
        row_of[:0] = [0] * len(band)
    return [*band, *grid]


# The row extents ``_table_grid_and_band`` measured for each table, read by ``_table_row_spans``.
_ROW_EXTENTS: "weakref.WeakKeyDictionary[Table, list[tuple[float, float]]]" = weakref.WeakKeyDictionary()
# The extent of each grid row below the band when ``_table_grid_and_band`` splits rows into records, read by ``_table_row_spans_of``.
_RECORD_EXTENTS: "weakref.WeakKeyDictionary[Table, list[tuple[float, float]]]" = weakref.WeakKeyDictionary()
# The extent of the cut row ``_table_grid_and_band`` put first in a table's band, read by ``_table_row_spans_of``.
_CUT_ROW_EXTENTS: "weakref.WeakKeyDictionary[Table, tuple[float, float]]" = weakref.WeakKeyDictionary()


def _table_grid_and_band(
    table: "Table",
    region: Optional["Page"] = None,
    within: Optional[tuple[float, float, float, float]] = None,
    *,
    split_rows: bool = False,
    row_of: list[int] | None = None,
) -> tuple[list[list[str | None]], list[list[str | None]]]:
    """The header rows taken out of row 0, and a grid with one row per ``table.rows`` entry.

    The grid holds whole words, each assigned to the cell holding its centre.

    ``extract()`` places each character by its own centre, so a word straddling
    a column boundary (a header spanning columns, a label wider than its cell)
    is cut into fragments across cells ("Digital Medi | a").

    ``region`` (default: the table's bbox) is the area whose words the grid must
    hold; pass the cropped page when re-extracting a region whose bbox is wider
    than the grid pdfplumber finds in it, e.g. after a header was merged in.

    ``within`` limits the cell text to words whose centre is in that box and in
    the table's own bbox (or on a line above it), for a region that was widened
    to keep the table's own rules: a note below the grid or text beside it is
    never put into its cells.

    ``split_rows`` splits a row band into one row per text line when the rules
    draw no lines between the records (see ``split_band_records``).

    ``row_of``: when a list is passed, it receives, for each grid row, the index of the table row
    it came from.

    The grid stays aligned with ``table.rows`` so that callers can still pick
    rows by index (``_split_stacked_table``); the header rows go above row 0.
    ``split_rows`` breaks that alignment, so only callers that read the whole
    grid pass it, and ``row_of`` maps its rows back.
    """
    cut_row: list[dict[str, Any]] = []
    try:
        if region is None:
            region = _crop(table.page, table.bbox)
        words = region.extract_words(
            x_tolerance=_CELL_WORD_X_TOLERANCE, return_chars=True,
        )
        # extract_words drops explicit space glyphs, which extract_text needs
        # to space words that are set tighter than its tolerance.
        words += [
            {**c, "chars": [c]} for c in region.chars if not c["text"].strip()
        ]
        page_order = {id(c): i for i, c in enumerate(region.chars)}
        if within is not None:
            tb = tuple(float(v) for v in table.bbox)
            # A line above the table (its caption or title) is attached to the table by
            # the overlap resolution and goes to the nearest header cell; text left,
            # right of or below it (a note, a neighbour) is not part of the grid.
            words = [
                w for w in words
                if _word_center_in_bbox(w, within) and (
                    _word_center_in_bbox(w, tb)
                    or (tb[0] <= (float(w["x0"]) + float(w["x1"])) / 2.0 <= tb[2]
                        and (float(w["top"]) + float(w["bottom"])) / 2.0 < tb[1])
                )
            ]
            above = [w for w in words if (float(w["top"]) + float(w["bottom"])) / 2.0 < tb[1]]
            if above and _column_rules_run_through(region, table, above):
                # The box cut through a drawn row: its rows' rules continue above the table pdfplumber found, so
                # the lines above are a record of the table, not its caption, and are not folded into row 0.
                cut_row = above
                words = [w for w in words if not any(w is a for a in above)]
    except Exception:
        # A targeted read cannot be limited to its target without the words: no grid, so the caller tries
        # its next strategy instead of taking text from outside the target.
        return [], ([] if within is not None else table.extract())

    rows = list(table.rows)
    buckets = [[[] for _ in row.cells] for row in rows]
    word_buckets: list[list[list[dict[str, Any]]]] = [[[] for _ in row.cells] for row in rows]

    def _gap(lo: float, hi: float, v: float) -> float:
        return 0.0 if lo <= v <= hi else min(abs(v - lo), abs(v - hi))

    # Words in no cell (inside a spanning header's missing cells, or between
    # cell boxes) go to the nearest cell: Table.extract() drops them.
    cells = [
        (cell, ri, ci)
        for ri, row in enumerate(rows)
        for ci, cell in enumerate(row.cells)
        if cell is not None
    ]
    if not cells:
        return [], table.extract()
    placed: list[tuple[dict[str, Any], int, int]] = []
    # Each row's (top, bottom) grown to cover the words placed in it: a word outside every
    # cell joins the nearest row's text, so its citation box must reach it too.
    extents = [(float(r.bbox[1]), float(r.bbox[3])) for r in rows]
    for w in words:
        cx = (float(w["x0"]) + float(w["x1"])) / 2.0
        cy = (float(w["top"]) + float(w["bottom"])) / 2.0
        home = next(
            ((ri, ci) for cell, ri, ci in cells
             if cell[0] <= cx < cell[2] and cell[1] <= cy < cell[3]),
            None,
        )
        if home is None:
            _, _, *home = min(
                (_gap(cell[1], cell[3], cy), _gap(cell[0], cell[2], cx), ri, ci)
                for cell, ri, ci in cells
            )
        buckets[home[0]][home[1]].extend(w["chars"])
        word_buckets[home[0]][home[1]].append(w)
        placed.append((w, home[0], home[1]))
        if str(w.get("text", "")).strip():
            top, bottom = extents[home[0]]
            extents[home[0]] = (min(top, float(w["top"])), max(bottom, float(w["bottom"])))
    _ROW_EXTENTS[table] = extents

    grid: list[list[Optional[str]]] = []
    record_extents: list[tuple[float, float]] = []
    for ri, (row, row_buckets) in enumerate(zip(rows, buckets)):
        cells = list(row.cells)
        # The first row is the header: its labels wrap in narrow columns, which
        # looks like records, so it is never split.
        bands = (
            split_record_bands(word_buckets[ri], cells) if split_rows and ri > 0 else None
        )
        grid.extend(
            [
                None if cell is None else (
                    pdfplumber_utils.extract_text(
                        sorted(chars, key=lambda c: page_order.get(id(c), 0))
                    ) if chars else ""
                )
                for cell, chars in zip(cells, band)
            ]
            for band in bands or [row_buckets]
        )
        record_extents.extend(_record_extents(bands, extents[ri]) if bands else [extents[ri]])
        if row_of is not None:
            row_of.extend([ri] * len(bands or [row_buckets]))
    _RECORD_EXTENTS[table] = record_extents
    try:
        banded = _split_merged_header_band(grid, rows, placed, region, page_order)
    except Exception:
        return [], grid
    # The header rows are prepended; what follows is row-aligned.
    added = len(banded) - len(grid)
    band = banded[:added]
    _CUT_ROW_EXTENTS.pop(table, None)
    if cut_row:
        band = [_cut_row_cells(rows[0], cut_row, page_order), *band]
        _CUT_ROW_EXTENTS[table] = (
            min(float(w["top"]) for w in cut_row), max(float(w["bottom"]) for w in cut_row),
        )
    return band, banded[added:]


def _record_extents(
    bands: list[list[list[dict[str, Any]]]], row: tuple[float, float],
) -> list[tuple[float, float]]:
    """(top, bottom) of each record a row spanning ``row`` was split into: the extent of its shown
    characters, with the first record reaching up to the row's top and the last down to its bottom."""
    out: list[tuple[float, float]] = []
    for band in bands:
        shown = [c for chars in band for c in chars if str(c.get("text", "")).strip()]
        if shown:
            out.append((min(float(c["top"]) for c in shown), max(float(c["bottom"]) for c in shown)))
        else:
            out.append(out[-1] if out else row)
    out[0] = (min(out[0][0], row[0]), out[0][1])
    out[-1] = (out[-1][0], max(out[-1][1], row[1]))
    return out


def _column_rules_run_through(region: "Page", table: "Table", above: list[dict[str, Any]]) -> bool:
    """True when every column boundary of the table's first row is a vertical rule that the page draws on up
    through the lines ``above`` the table: they sit in a drawn row whose top rule lies outside ``region``. A
    caption or title above a table has no column rules through it."""
    first = [c for c in table.rows[0].cells if c is not None]
    bounds = [float(c[2]) for c in first[:-1]]
    if not bounds:
        return False
    top = min(float(w["top"]) for w in above)
    bottom = float(table.bbox[1])
    try:
        # the whole page's rules: a crop keeps only the objects inside it, and the cut row's rules start above it
        page = getattr(region, "root_page", None) or region
        edges = [e for e in page.vertical_edges if float(e["top"]) < bottom and float(e["bottom"]) > top]
    except Exception:
        return False
    return all(
        any(
            abs(float(e["x0"]) - x) <= _RULE_TOLERANCE
            and float(e["top"]) <= top + _RULE_TOLERANCE and float(e["bottom"]) >= bottom - _RULE_TOLERANCE
            for e in edges
        )
        for x in bounds
    )


def _cut_row_cells(
    row: "Row", words: list[dict[str, Any]], page_order: dict[int, int],
) -> list[Optional[str]]:
    """The cells of a drawn row cut by the box: its words placed in the columns of ``row`` by their centre."""
    cells = list(row.cells)
    present = [i for i, c in enumerate(cells) if c is not None]
    chars: list[list[dict[str, Any]]] = [[] for _ in cells]
    for w in words:
        cx = (float(w["x0"]) + float(w["x1"])) / 2.0
        i = next((i for i in present if cells[i][0] <= cx < cells[i][2]), None)
        if i is None:
            i = min(present, key=lambda i: min(abs(cx - cells[i][0]), abs(cx - cells[i][2])))
        chars[i].extend(w["chars"])
    return [
        None if cell is None else (
            pdfplumber_utils.extract_text(sorted(cs, key=lambda c: page_order.get(id(c), 0))) if cs else ""
        )
        for cell, cs in zip(cells, chars)
    ]


_MONTH_WORDS = frozenset(
    "january february march april may june july august september october "
    "november december jan feb mar apr jun jul aug sep sept oct nov dec".split()
)
_DATA_NUMBER = re.compile(r"^[(\-\u2013\u2212]?[$\u20ac\u00a3\u00a5]?\d[\d,]*(?:\.\d+)?%?\)?$")
_YEAR_NUMBER = re.compile(r"^(?:19|20)\d{2}$")
# A rule this thin (pt) is an underline, not a box edge.
_RULE_MAX_THICKNESS = 2.5
_RULE_MIN_WIDTH = 15.0


def _phrase_text(phrase: list[dict[str, Any]]) -> str:
    """A phrase's words with one space between them.

    Words are split at the cell-assignment tolerance, so a gap is a real gap;
    ``extract_text`` would fuse the ones set closer than its own tolerance
    ("FiscalYearsEnded") where the file carries no space glyph.
    """
    return " ".join(str(w["text"]) for w in phrase)


def _line_phrases(line: list[tuple[dict[str, Any], int]]) -> list[list[dict[str, Any]]]:
    """Split a text line into phrases: runs of words set with a word space between them."""
    height = sum(float(w["bottom"]) - float(w["top"]) for w, _ in line) / len(line)
    phrases: list[list[dict[str, Any]]] = []
    for w, _ in line:
        if phrases and float(w["x0"]) - float(phrases[-1][-1]["x1"]) <= 0.8 * height:
            phrases[-1].append(w)
        else:
            phrases.append([w])
    return phrases


def _rejoin_split_phrases(
    grid: list[list[str | None]],
    rows: list[Any],
    placed: list[tuple[dict[str, Any], int, int]],
    lines: list[list[tuple[dict[str, Any], int]]],
) -> list[list[str | None]]:
    """Keep each phrase of a heading row in one cell.

    Cells are cut where the values' edges are, so a heading set over them
    ("December 31,") can be cut in two. The phrase goes to the column whose
    values it overlaps most; the lines of a cell stay on their own lines.
    """
    ncols = len(grid[0])
    column_of = {id(w): ci for ln in lines for w, ci in ln}
    phrases = [_line_phrases(ln) for ln in lines]
    if not any(
        len({column_of[id(w)] for w in ph}) > 1 for line in phrases for ph in line
    ):
        return grid
    spans: list[list[float] | None] = [None] * ncols
    for w, ri, ci in placed:
        if ri == 0 or not str(w["text"]).strip():
            continue
        e = spans[ci]
        x0, x1 = float(w["x0"]), float(w["x1"])
        spans[ci] = [x0, x1] if e is None else [min(e[0], x0), max(e[1], x1)]
    if any(sp is None for sp in spans):
        return grid
    cells: list[list[str]] = [[] for _ in range(ncols)]
    for line in phrases:
        for ph in line:
            x0, x1 = float(ph[0]["x0"]), float(ph[-1]["x1"])
            overlap = [min(x1, sp[1]) - max(x0, sp[0]) for sp in spans]  # type: ignore[index]
            if max(overlap) <= 0:
                return grid
            col = next(c for c in range(ncols) if overlap[c] >= 0.8 * max(overlap))
            cells[col].append(_phrase_text(ph))
    # Row 0 is only heading lines here: whatever is not text stays as it was.
    return [["\n".join(c) for c in cells], *grid[1:]]



def _split_merged_header_band(
    grid: list[list[str | None]],
    rows: list[Any],
    placed: list[tuple[dict[str, Any], int, int]],
    region: "Page",
    page_order: dict[int, int],
) -> list[list[str | None]]:
    """Give the header lines at the top of a borderless grid their own rows.

    A text-aligned grid has no rule between the column headings and the first
    value line, so both land in row 0 ("2012\\nTotal ... | 2011\\n2,647"). Its
    columns are cut where the values' edges are, which is not where a heading
    sits: right-aligned values leave the heading's centre in the column to the
    left. Row 0 is split per text line when the line the first value is on has
    heading lines above it; each heading phrase goes to the column whose values
    (plus a rule drawn over only that column) it overlaps most.
    """
    if len(grid) < 2 or not grid[0] or any(c is None for row in grid for c in row):
        return grid
    ncols = len(grid[0])
    row0 = [(w, ci) for w, ri, ci in placed if ri == 0]
    text_words = [(w, ci) for w, ci in row0 if str(w["text"]).strip()]
    if len(text_words) < 2:
        return grid

    # Text lines of row 0, top to bottom.
    lines: list[list[tuple[dict[str, Any], int]]] = []
    for w, ci in sorted(text_words, key=lambda t: (float(t[0]["top"]), float(t[0]["x0"]))):
        cy = (float(w["top"]) + float(w["bottom"])) / 2.0
        if lines:
            last = lines[-1]
            lcy = sum((float(a["top"]) + float(a["bottom"])) / 2.0 for a, _ in last) / len(last)
            ref = min(float(w["bottom"]) - float(w["top"]),
                      float(last[0][0]["bottom"]) - float(last[0][0]["top"])) or 1.0
            if abs(cy - lcy) < 0.6 * ref:
                last.append((w, ci))
                continue
        lines.append([(w, ci)])
    if len(lines) < 2:
        return grid

    def _is_value(line: list[tuple[dict[str, Any], int]], i: int) -> bool:
        w, ci = line[i]
        text = str(w["text"]).strip()
        if ci < 1 or not _DATA_NUMBER.match(text) or _YEAR_NUMBER.match(text):
            return False
        for j in (i - 1, i + 1):
            if 0 <= j < len(line) and str(line[j][0]["text"]).strip().lower().rstrip(".,") in _MONTH_WORDS:
                return False
        return True

    ordered = [sorted(ln, key=lambda t: float(t[0]["x0"])) for ln in lines]
    k = next((n for n, ln in enumerate(ordered) if any(_is_value(ln, i) for i in range(len(ln)))), None)
    if k is None:
        return _rejoin_split_phrases(grid, rows, placed, ordered)
    if k == 0:
        return grid
    a = next((n for n in range(k) if any(ci >= 1 for _, ci in ordered[n])), None)
    if a is None:
        return grid
    # Label lines right above the first value line are its wrapped label, not
    # a heading: a heading line has text over a value column.
    b = k
    while b > a and all(ci == 0 for _, ci in ordered[b - 1]):
        b -= 1
    header = ordered[a:b]

    # Extent of each column's values, from every line that is not a heading.
    header_ids = {id(w) for ln in header for w, _ in ln}
    extents: list[list[float] | None] = [None] * ncols
    for w, _ri, ci in placed:
        if id(w) in header_ids or not str(w["text"]).strip():
            continue
        e = extents[ci]
        x0, x1 = float(w["x0"]), float(w["x1"])
        extents[ci] = [x0, x1] if e is None else [min(e[0], x0), max(e[1], x1)]
    for ci in range(ncols):
        if extents[ci] is None:
            cell = rows[0].cells[ci]
            if cell is None:
                return grid
            extents[ci] = [float(cell[0]), float(cell[2])]

    # An underline over exactly one column belongs to that column's heading.
    top0 = min(float(w["top"]) for ln in header for w, _ in ln) - 3.0
    top1 = min(float(w["top"]) for w, _ in ordered[k])
    try:
        rules = [
            (float(o["x0"]), float(o["x1"]))
            for o in list(region.lines) + list(region.rects)
            if float(o["bottom"]) - float(o["top"]) <= _RULE_MAX_THICKNESS
            and float(o["x1"]) - float(o["x0"]) >= _RULE_MIN_WIDTH
            and top0 <= float(o["top"]) <= top1
        ]
    except Exception:
        rules = []
    spans = [list(e) for e in extents]  # type: ignore[arg-type]
    for r0, r1 in rules:
        hit = [ci for ci in range(ncols) if min(r1, extents[ci][1]) > max(r0, extents[ci][0])]  # type: ignore[index]
        if len(hit) == 1:
            spans[hit[0]][0] = min(spans[hit[0]][0], r0)
            spans[hit[0]][1] = max(spans[hit[0]][1], r1)

    def _column_of(x0: float, x1: float) -> int:
        overlap = [min(x1, spans[c][1]) - max(x0, spans[c][0]) for c in range(ncols)]
        top = max(overlap)
        if top > 0:
            # A heading over several columns (within 20% of the best overlap)
            # sits in the leftmost of them.
            return next(c for c in range(ncols) if overlap[c] >= 0.8 * top)
        mid = (x0 + x1) / 2.0
        return min(range(ncols), key=lambda c: (abs(mid - (spans[c][0] + spans[c][1]) / 2.0), c))

    header_rows: list[list[str | None]] = []
    for ln in header:
        phrases = _line_phrases(ln)
        cells: list[list[str]] = [[] for _ in range(ncols)]
        for ph in phrases:
            cells[_column_of(float(ph[0]["x0"]), float(ph[-1]["x1"]))].append(
                _phrase_text(ph)
            )
        header_rows.append([" ".join(c) for c in cells])
    # Readers take one header row, so the band is one row: a cell's heading
    # lines stay on their own lines ("As at 31 December\n2012").
    header_rows = [[
        "\n".join(r[c] for r in header_rows if r[c]) for c in range(ncols)
    ]]

    # Row 0 keeps the lines that are not headings, split by cell as before.
    centres = [
        sum((float(w["top"]) + float(w["bottom"])) / 2.0 for w, _ in ln) / len(ln)
        for ln in ordered
    ]
    keep = [[] for _ in range(ncols)]
    for w, ri, ci in placed:
        if ri != 0 or id(w) in header_ids:
            continue
        if not str(w["text"]).strip():
            cy = (float(w["top"]) + float(w["bottom"])) / 2.0
            near = min(range(len(centres)), key=lambda n: abs(centres[n] - cy))
            if a <= near < b:
                continue
        keep[ci].extend(w["chars"])
    first = [
        pdfplumber_utils.extract_text(sorted(ch, key=lambda c: page_order.get(id(c), 0))) if ch else ""
        for ch in keep
    ]
    return [*header_rows, first, *grid[1:]]



# --- records inside a ruled row band ---------------------------------------------------


def split_record_bands(
    cell_words: list[list[dict[str, Any]]],
    row_cells: list[Optional[tuple[float, float, float, float]]],
) -> Optional[list[list[list[dict[str, Any]]]]]:
    """A ruled row's words as one list of per-cell char lists per record, or None.

    None keeps the row whole: fewer than two records, or no key cell. Space glyphs
    travel with the record whose line holds them."""
    idx = [i for i, c in enumerate(row_cells) if c is not None]
    if not idx:
        return None
    shown = [w for ws in cell_words for w in ws if str(w.get("text", "")).strip()]
    if len(shown) < 2:
        return None
    lines = band_lines(shown)
    if len(lines) < 2:
        return None
    cols = [(row_cells[i][0], row_cells[i][2]) for i in idx]
    # A word's column is the cell it was put in: the band analysis never re-decides it.
    column_of = {id(w): j for j, i in enumerate(idx) for w in cell_words[i]}
    groups = split_band_records(lines, cols, ruled_cell=True, column_of_word=lambda w: column_of.get(id(w)))
    if len(groups) < 2:
        return None
    record_of = {id(w): gi for gi, g in enumerate(groups) for ln in g for w in ln["w"]}
    line_cy = [(ln["cy"], gi) for gi, g in enumerate(groups) for ln in g]
    bands: list[list[list[Any]]] = [[[] for _ in cell_words] for _ in groups]
    for ci, ws in enumerate(cell_words):
        for w in ws:
            gi = record_of.get(id(w))
            if gi is None:
                # a space glyph: it goes with the record of the nearest line
                cy = (float(w["top"]) + float(w["bottom"])) / 2.0
                gi = min(line_cy, key=lambda t: abs(t[0] - cy))[1]
            bands[gi][ci].extend(w["chars"])
    return bands


_TARGET_MIN_IOU = 0.5


def _extract_table_by_words(
    page: "Page",
    settings: Optional[dict[str, Any]] = None,
    target: Optional[tuple[float, float, float, float]] = None,
    info: Optional[dict[str, Any]] = None,
) -> Optional[list[list[Optional[str]]]]:
    """``page.extract_table(settings)`` built on ``_table_grid_by_words``.

    With ``target``, the table whose bbox best matches it is used, and only
    words centred in it become cell text. A best match covering less than
    ``_TARGET_MIN_IOU`` of the target is no match: a small ruled block inside a
    larger table would otherwise stand for the whole of it, since words outside
    a grid's cells are assigned to its nearest cell."""
    return _extract_table_and_spans(page, settings, target, info)[0]


def _extract_table_and_spans(
    page: "Page",
    settings: Optional[dict[str, Any]] = None,
    target: Optional[tuple[float, float, float, float]] = None,
    info: Optional[dict[str, Any]] = None,
) -> tuple[Optional[list[list[Optional[str]]]], Optional[list[tuple[float, float]]]]:
    """``_extract_table_by_words`` and the (top, bottom) of each of its rows."""
    tables = page.find_tables(settings) if settings else page.find_tables()
    if not tables:
        return None, None
    if target is None:
        # Same pick as pdfplumber's extract_table: most cells, then topmost, leftmost.
        largest = min(tables, key=lambda t: (-len(t.cells), t.bbox[1], t.bbox[0]))
        band, body = _table_grid_and_band(largest, page)
        return [*band, *body], _table_row_spans(largest, len(band))
    # Candidates must reach the cutoff by their exact IoU; among them the best match wins
    # (IoU to two places, then most cells, then topmost, leftmost).
    matching = [t for t in tables if _iou(tuple(t.bbox), target) >= _TARGET_MIN_IOU]
    if not matching:
        return None, None
    largest = min(
        matching,
        key=lambda t: (-round(_iou(tuple(t.bbox), target), 2), -len(t.cells), t.bbox[1], t.bbox[0]),
    )
    own = tuple(float(v) for v in largest.bbox)
    if info is not None:
        info["bbox"] = own
        info["table"] = largest
    # The table is published with its own extent reaching up to the target's top (``_region_bbox``): its cells hold
    # every word of that extent, edge cells outside the target included, and nothing below or beside it.
    row_of: list[int] = []
    grid = _table_grid_by_words(
        largest, region=page, within=_published_extent(own, target), split_rows=True, row_of=row_of,
    )
    return grid, _table_row_spans_of(largest, row_of, len(grid))


def _published_extent(
    own: tuple[float, float, float, float], target: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    """The words a ruled table matched to *target* is published with: its own extent, up to the target's top."""
    return (own[0], min(own[1], target[1]), own[2], own[3])


def _table_row_spans(table: "Table", n_band: int) -> list[tuple[float, float]]:
    """(top, bottom) of each row of ``[*band, *grid]`` from ``_table_grid_and_band``.

    shortcut: the header band rows and row 0 all get row 0's span, as the band was cut out of
    it; split the span at the band's last line if a header row's or first row's box matters.
    """
    spans = _ROW_EXTENTS.get(table) or [(float(r.bbox[1]), float(r.bbox[3])) for r in table.rows]
    return spans[:1] * n_band + spans


def _table_row_spans_of(
    table: "Table", row_of: list[int], n_rows: int,
) -> Optional[list[tuple[float, float]]]:
    """(top, bottom) of each grid row by the table row it came from (``row_of``), or None
    when the mapping does not cover the grid. The records a row was split into each get their
    own span; the header band rows get row 0's."""
    if not row_of or len(row_of) != n_rows:
        return None
    spans = _ROW_EXTENTS.get(table) or [(float(r.bbox[1]), float(r.bbox[3])) for r in table.rows]
    if any(not 0 <= i < len(spans) for i in row_of):
        return None
    out = [spans[i] for i in row_of]
    records = _RECORD_EXTENTS.get(table)
    if records:
        out[-len(records):] = records
    cut = _CUT_ROW_EXTENTS.get(table)
    if cut is not None:
        out[0] = cut
    return out


def _remember_row_spans(
    known: dict[int, tuple[list[Optional[str]], tuple[float, float]]],
    grid: Optional[list[list[Optional[str]]]],
    spans: Optional[list[tuple[float, float]]],
) -> None:
    """Record each row list of *grid* with its span, for ``_known_row_spans``.

    The entry holds the row itself, so its id cannot be reused while *known* lives.
    """
    if grid and spans and len(spans) == len(grid):
        known.update((id(row), (row, span)) for row, span in zip(grid, spans))


def _known_row_spans(
    known: dict[int, tuple[list[Optional[str]], tuple[float, float]]],
    grid: Optional[list[list[Optional[str]]]],
) -> Optional[list[tuple[float, float]]]:
    """Spans of *grid* when every row is a list recorded by ``_remember_row_spans``.

    Splitting and stacking candidates reuse the row lists, so their spans follow;
    a grid extracted again has new rows and gets None.
    """
    spans = []
    for row in grid or ():
        entry = known.get(id(row))
        if entry is None or entry[0] is not row:
            return None
        spans.append(entry[1])
    return spans or None


def _trim_with_spans(
    grid: Optional[list[list[Optional[str]]]],
    spans: Optional[list[tuple[float, float]]],
) -> tuple[Optional[list[list[Optional[str]]]], Optional[list[tuple[float, float]]]]:
    """``_trim_empty_rows_cols(grid)`` and the spans of the rows it keeps (None when they do not line up)."""
    clean = _trim_empty_rows_cols(grid)
    if not clean or not spans or len(spans) != len(grid):
        return clean, None
    kept = [s for row, s in zip(grid, spans) if any(c is not None and str(c).strip() for c in row)]
    return clean, kept if len(kept) == len(clean) else None


# Share of the characters inside a table's bbox its grid must keep. Below it the
# grid is lossy (typically a chart's value labels read as a table) and the
# region is better emitted as text.
_GRID_MIN_WORD_COVERAGE = 0.9


def _grid_char_coverage(grid: list[list[Optional[str]]], words: list[dict[str, Any]]) -> float:
    """Share of the words' non-space characters that the grid's cells hold.
    Characters rather than tokens, so differences in word splitting don't count."""
    ref = Counter(ch for w in words for ch in str(w.get("text", "")) if not ch.isspace())
    if not ref:
        return 1.0
    got = Counter(
        ch for row in (grid or []) for c in row if c for ch in c if not ch.isspace()
    )
    return sum((got & ref).values()) / sum(ref.values())


def _demote_lossy_tables(
    regions: list[LayoutRegion],
    all_words: list[dict[str, Any]],
    gutter_x: Optional[float] = None,
) -> list[LayoutRegion]:
    """Re-emit as text any TABLE whose grid drops part of the text inside it."""
    out: list[LayoutRegion] = []
    for r in regions:
        if r.type != LayoutRegionType.TABLE or not r.table_grid or r.from_model_grid:
            out.append(r)
            continue
        words = [w for w in all_words if _word_center_in_bbox(w, r.bbox)]
        if _grid_char_coverage(r.table_grid, words) >= _GRID_MIN_WORD_COVERAGE:
            out.append(r)
            continue
        out.extend(_text_regions_from_words(words, gutter_x) or [r])
    return out


# A table's rules are drawn on its cell edges, so they stick out past its bbox by
# half their thickness. The ruled pass selects objects in a box this much wider,
# or the grid loses its outer rules.
_RULE_TOLERANCE = 2.0


# A layout model's table box can stop a fraction of a point inside a ruled table's outer border. Cropped to the box, that border is
# gone and pdfplumber merges the row beside it into its neighbour (a header row into the first data row). A ruled line this close
# outside a side, running along most of it, is the border: the side is moved out to it.
_BORDER_SNAP_PT = 3.0
_BORDER_MIN_SPAN = 0.5


def _snap_to_border(page: "Page", bbox: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """*bbox* with each side moved out to a ruled line just outside it; a side with none is left as it is."""
    x0, top, x1, bottom = bbox
    try:
        edges = page.edges
    except Exception:
        return bbox

    def span(a0: float, a1: float, b0: float, b1: float) -> float:
        """The share of [b0, b1] that [a0, a1] covers."""
        return (min(a1, b1) - max(a0, b0)) / (b1 - b0) if b1 > b0 else 0.0

    new_x0, new_top, new_x1, new_bottom = bbox
    for edge in edges:
        try:
            ex0, ex1, etop, ebottom = float(edge["x0"]), float(edge["x1"]), float(edge["top"]), float(edge["bottom"])
        except (KeyError, TypeError, ValueError):
            continue
        if edge.get("orientation") == "h" and span(ex0, ex1, x0, x1) >= _BORDER_MIN_SPAN:
            if top - _BORDER_SNAP_PT <= etop < top:
                new_top = min(new_top, etop)
            if bottom < ebottom <= bottom + _BORDER_SNAP_PT:
                new_bottom = max(new_bottom, ebottom)
        elif edge.get("orientation") == "v" and span(etop, ebottom, top, bottom) >= _BORDER_MIN_SPAN:
            if x0 - _BORDER_SNAP_PT <= ex0 < x0:
                new_x0 = min(new_x0, ex0)
            if x1 < ex1 <= x1 + _BORDER_SNAP_PT:
                new_x1 = max(new_x1, ex1)
    return new_x0, new_top, new_x1, new_bottom


def _reextract_grid_for_bbox(
    page,
    bbox: Tuple[float, float, float, float],
    page_w: float,
    page_h: float,
) -> Optional[List[List[Optional[str]]]]:
    return _reextract_table(page, bbox, page_w, page_h)[0]


def _reextract_grid_and_bbox(
    page: "Page",
    bbox: tuple[float, float, float, float],
    page_w: float,
    page_h: float,
) -> tuple[Optional[list[list[Optional[str]]]], Optional[tuple[float, float, float, float]]]:
    """The grid for the box and, when it is the table's own ruled grid, that
    table's bbox: words of the box outside it are not in the grid and must stay
    text."""
    grid, own, _spans = _reextract_table(page, bbox, page_w, page_h)
    return grid, own


def _reextract_grid_and_spans(
    page: "Page",
    bbox: tuple[float, float, float, float],
    page_w: float,
    page_h: float,
) -> tuple[Optional[list[list[Optional[str]]]], Optional[list[tuple[float, float]]]]:
    """``_reextract_grid_for_bbox`` and the (top, bottom) of each of its rows."""
    grid, _own, spans = _reextract_table(page, bbox, page_w, page_h)
    return grid, spans


def _reextract_table(
    page: "Page",
    bbox: tuple[float, float, float, float],
    page_w: float,
    page_h: float,
) -> tuple[
    Optional[list[list[Optional[str]]]],
    Optional[tuple[float, float, float, float]],
    Optional[list[tuple[float, float]]],
]:
    """The grid for the box, the table's own bbox when the grid is its ruled
    grid (words of the box outside it are not in the grid and must stay text),
    and the (top, bottom) of each grid row."""
    target = _clamp_bbox(_snap_to_border(page, bbox), page_w, page_h)
    try:
        sub = page.within_bbox(target)
    except Exception:
        return None, None, None
    if sub is None:
        return None, None, None
    try:
        ruled_sub = page.within_bbox(_clamp_bbox(
            (target[0] - _RULE_TOLERANCE, target[1] - _RULE_TOLERANCE,
             target[2] + _RULE_TOLERANCE, target[3] + _RULE_TOLERANCE),
            page_w, page_h,
        ))
    except Exception:
        ruled_sub = None

    strategies = [
        None,  # pdfplumber defaults (rule lines)
        {"vertical_strategy": "text",
         "horizontal_strategy": "lines",
         "intersection_tolerance": 5},
        {"vertical_strategy": "text",
         "horizontal_strategy": "text",
         "intersection_tolerance": 5},
    ]
    try:
        bbox_words = sub.extract_words()
    except Exception:
        bbox_words = []

    # Most columns wins, but only among grids that keep the table's words: the
    # text strategies can split a chart's value labels into more columns while
    # silently dropping some of them. A ruled grid is the exception: the text
    # strategies split prose at every word gap and always out-count it, so a
    # ruled grid that keeps the words wins outright.
    best: Optional[List[List[Optional[str]]]] = None
    best_spans: Optional[list[tuple[float, float]]] = None
    best_key: tuple[bool, float] = (False, -1.0)
    for s in strategies:
        ruled = s is None and ruled_sub is not None
        info: dict[str, Any] = {}
        try:
            grid, spans = (
                _extract_table_and_spans(ruled_sub, s, target, info) if ruled
                else _extract_table_and_spans(sub, s)
            )
        except Exception:
            grid = spans = None
        clean, spans = _trim_with_spans(grid, spans)
        if not clean or len(clean) < 2 or not clean[0]:
            continue
        if ruled:
            # Words outside the matched table are not its text: they stay text regions.
            own = info.get("bbox")
            try:
                ref = [
                    w for w in ruled_sub.extract_words()
                    if _word_center_in_bbox(w, target if own is None else _published_extent(own, target))
                ]
            except Exception:
                ref = bbox_words
        else:
            ref = bbox_words
        if (ruled and _grid_char_coverage(clean, ref) >= _GRID_MIN_WORD_COVERAGE and max(len(r) for r in clean) >= 2
                and not _lattice_misses_columns(info.get("table"), target, ruled_sub)):
            return clean, info.get("bbox"), spans
        # Every grid that enters the ranking is scored against the same words: the box's.
        coverage = _grid_char_coverage(clean, bbox_words)
        keeps_words = coverage >= _GRID_MIN_WORD_COVERAGE
        key = (keeps_words, float(len(clean[0])) if keeps_words else coverage)
        if key > best_key:
            best_key = key
            best, best_spans = clean, spans
    return best, None, best_spans


def _lattice_misses_columns(
    table: "Table | None", target: tuple[float, float, float, float], region: "Page | None",
) -> bool:
    """The ruled table rules only some of the box's columns: words beside it in the box sit on its rows' text lines
    and align as a column (``table_reconcile.is_sub_area``, the evidence path's test). Words below or above it, a
    footer or a caption, do not count."""
    if table is None or region is None:
        return False
    from app.modules.parsers.pdf import table_reconcile

    try:
        return table_reconcile.is_sub_area(table, target, region.extract_words())
    except Exception:
        return False


def _detect_borderless_tables(
    page,
    page_w: float,
    page_h: float,
    all_words: List[Dict[str, Any]],
    image_bboxes: List[Tuple[float, float, float, float]],
) -> List[LayoutRegion]:
    ws_sorted = sorted(
        all_words, key=lambda w: (float(w["top"]), float(w["x0"]))
    )
    y_rows: List[List[Dict[str, Any]]] = []
    for w in ws_sorted:
        try:
            cy = (float(w["top"]) + float(w["bottom"])) / 2.0
        except (KeyError, ValueError, TypeError):
            continue
        if y_rows:
            prev = y_rows[-1][-1]
            pcy = (float(prev["top"]) + float(prev["bottom"])) / 2.0
            ref = min(
                float(prev["bottom"]) - float(prev["top"]),
                float(w["bottom"]) - float(w["top"]),
            ) or 1.0
            if abs(cy - pcy) < 0.6 * ref:
                y_rows[-1].append(w)
                continue
        y_rows.append([w])

    row_recs: List[Dict[str, Any]] = []
    for line in y_rows:
        if not line:
            continue
        try:
            x0 = min(float(w["x0"]) for w in line)
            x1 = max(float(w["x1"]) for w in line)
            y0 = min(float(w["top"]) for w in line)
            y1 = max(float(w["bottom"]) for w in line)
        except (KeyError, ValueError, TypeError):
            continue
        n_num = 0
        n_words = 0
        for w in line:
            n_words += 1
            t = str(w.get("text", ""))
            if any(ch.isdigit() for ch in t):
                digits = sum(1 for ch in t if ch.isdigit())
                non_num = sum(
                    1 for ch in t
                    if not (ch.isdigit() or ch in "$(),.%\u2014-\u2013 ")
                )
                if digits >= 1 and non_num <= 1:
                    n_num += 1
        row_recs.append({
            "x0": x0, "x1": x1, "y0": y0, "y1": y1,
            "cy": (y0 + y1) / 2.0,
            "h": max(1.0, y1 - y0),
            "n_num": n_num,
            "n_words": n_words,
        })

    if not row_recs:
        return []
    row_recs.sort(key=lambda r: r["cy"])

    num_x0s = [r["x0"] for r in row_recs if r["n_num"] >= 1]
    if num_x0s:
        data_left = min(num_x0s)
    else:
        data_left = min((r["x0"] for r in row_recs), default=0.0)

    def _row_kind(r: Dict[str, Any]) -> str:
        if r["n_num"] >= 1:
            return "tabular"
        indent = r["x0"] - data_left
        width = r["x1"] - r["x0"]
        if indent > 40.0:
            return "prose"
        if width > 0.7 * page_w and r["n_words"] >= 6:
            return "prose"
        return "structural"

    bands: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    pending_struct = 0
    prev: Optional[Dict[str, Any]] = None
    for r in row_recs:
        gap = (r["cy"] - prev["cy"]) if prev else 0.0
        ref_h = r["h"]
        kind = _row_kind(r)
        big_gap = prev is not None and gap > max(22.0, ref_h * 2.4)
        if kind == "tabular":
            if current and big_gap:
                bands.append(current)
                current = []
            current.append(r)
            pending_struct = 0
        elif kind == "structural":
            if current:
                if big_gap:
                    bands.append(current)
                    current = []
                    pending_struct = 0
                else:
                    pending_struct += 1
                    if pending_struct > 3:
                        bands.append(current)
                        current = []
                        pending_struct = 0
        else:
            if current:
                bands.append(current)
                current = []
            pending_struct = 0
        prev = r
    if current:
        bands.append(current)

    settings_text = {
        "vertical_strategy": "text",
        "horizontal_strategy": "text",
        "intersection_tolerance": 5,
    }
    settings_lines = {
        "vertical_strategy": "text",
        "horizontal_strategy": "lines",
        "intersection_tolerance": 5,
    }

    out: List[LayoutRegion] = []
    for band in bands:
        if len(band) < 2:
            continue

        by0 = min(r["y0"] for r in band)
        by1 = max(r["y1"] for r in band)
        band_h = band[0]["h"]

        def _looks_like_header(rec: Dict[str, Any]) -> bool:
            txt_words = [
                w for w in all_words
                if rec["y0"] - 1 <= (float(w["top"]) + float(w["bottom"])) / 2 <= rec["y1"] + 1
            ]
            txt = " ".join(str(w.get("text", "")) for w in txt_words).lower()
            if not txt.strip():
                return False
            if any(k in txt for k in (
                "months ended", "year ended", "ended", "january", "february",
                "march", "april", "may", "june", "july", "august",
                "september", "october", "november", "december",
            )):
                return True
            toks = txt.split()
            if toks and all(
                t.strip("$(),.%") .isdigit() and len(t.strip("$(),.%")) == 4
                for t in toks
            ):
                return True
            return False

        hdr_top = by0
        idx = row_recs.index(band[0])
        j = idx - 1
        folded = 0
        while j >= 0 and folded < 3:
            cand = row_recs[j]
            gap = hdr_top - cand["y1"]
            if gap > max(14.0, band_h * 1.5):
                break
            if not _looks_like_header(cand):
                break
            hdr_top = cand["y0"]
            j -= 1
            folded += 1

        data_x0 = min(r["x0"] for r in band)
        data_x1 = max(r["x1"] for r in band)
        hdr_words = [
            w for w in all_words
            if hdr_top - 2 <= (float(w["top"]) + float(w["bottom"])) / 2 < by0 - 1
            and float(w["x0"]) >= data_x0 - 2.0
        ]
        if hdr_words:
            data_x1 = max(data_x1, max(float(w["x1"]) for w in hdr_words))

        bbox = _clamp_bbox(
            (data_x0 - 2.0, hdr_top - 2.0, data_x1 + 2.0, by1 + 2.0),
            page_w, page_h,
        )

        if any(_overlap_ratio(bbox, ib) > 0.5 for ib in image_bboxes):
            continue

        best_clean: Optional[List[List[Optional[str]]]] = None
        best_spans: Optional[list[tuple[float, float]]] = None
        best_cols = 0
        try:
            sub = page.within_bbox(bbox)
        except Exception:
            sub = None
        if sub is not None:
            for s in (settings_text, settings_lines):
                try:
                    grid, spans = _extract_table_and_spans(sub, s)
                except Exception:
                    grid = spans = None
                clean, spans = _trim_with_spans(grid, spans)
                if not clean or len(clean) < 2 or not clean[0]:
                    continue
                n_cols = len(clean[0])
                if n_cols > best_cols:
                    best_cols = n_cols
                    best_clean, best_spans = clean, spans

        clean = best_clean
        if not clean or len(clean) < 2 or not clean[0] or len(clean[0]) < 2:
            continue
        total = sum(len(r) for r in clean)
        filled = sum(1 for r in clean for c in r if c and str(c).strip())
        if total <= 0 or filled / total < 0.35:
            continue
        text = _grid_to_text(clean)
        out.append(LayoutRegion(
            type=LayoutRegionType.TABLE,
            bbox=bbox,
            text=text,
            table_grid=clean,
            table_row_spans=best_spans,
        ))
    return out


def _detect_table_boxes_from_vectors(
    page,
    page_w: float,
    page_h: float,
) -> List[Tuple[float, float, float, float]]:
    min_len = max(20.0, page_w * 0.02)
    h_segs: List[Tuple[float, float, float]] = []
    v_segs: List[Tuple[float, float, float]] = []

    try:
        lines = page.lines or []
    except Exception:
        lines = []
    for ln in lines:
        try:
            x0 = float(ln["x0"]); x1 = float(ln["x1"])
            y0 = float(ln["top"]); y1 = float(ln["bottom"])
        except (KeyError, ValueError, TypeError):
            continue
        if x1 < x0:
            x0, x1 = x1, x0
        if y1 < y0:
            y0, y1 = y1, y0
        dx, dy = x1 - x0, y1 - y0
        if dy <= 2.0 and dx >= min_len:
            h_segs.append((x0, x1, (y0 + y1) / 2.0))
        elif dx <= 2.0 and dy >= min_len:
            v_segs.append((y0, y1, (x0 + x1) / 2.0))

    try:
        rects = page.rects or []
    except Exception:
        rects = []
    for rc in rects:
        try:
            x0 = float(rc["x0"]); x1 = float(rc["x1"])
            y0 = float(rc["top"]); y1 = float(rc["bottom"])
        except (KeyError, ValueError, TypeError):
            continue
        if x1 < x0:
            x0, x1 = x1, x0
        if y1 < y0:
            y0, y1 = y1, y0
        if (x1 - x0) < min_len or (y1 - y0) < 5.0:
            continue
        h_segs.append((x0, x1, y0))
        h_segs.append((x0, x1, y1))
        v_segs.append((y0, y1, x0))
        v_segs.append((y0, y1, x1))

    if len(h_segs) < 2 or len(v_segs) < 2:
        return []

    n_h, n_v = len(h_segs), len(v_segs)
    parent = list(range(n_h + n_v))

    def _find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def _union(i: int, j: int) -> None:
        ri, rj = _find(i), _find(j)
        if ri != rj:
            parent[ri] = rj

    tol = 3.0
    for i, (hx0, hx1, hy) in enumerate(h_segs):
        for j, (vy0, vy1, vx) in enumerate(v_segs):
            if (hx0 - tol) <= vx <= (hx1 + tol) and (vy0 - tol) <= hy <= (vy1 + tol):
                _union(i, n_h + j)

    comp: Dict[int, Dict[str, Any]] = {}
    for i, (hx0, hx1, hy) in enumerate(h_segs):
        r = _find(i)
        d = comp.setdefault(r, {"x0": hx0, "x1": hx1, "y0": hy, "y1": hy,
                                "nh": 0, "nv": 0})
        d["x0"] = min(d["x0"], hx0); d["x1"] = max(d["x1"], hx1)
        d["y0"] = min(d["y0"], hy);  d["y1"] = max(d["y1"], hy)
        d["nh"] += 1
    for j, (vy0, vy1, vx) in enumerate(v_segs):
        r = _find(n_h + j)
        d = comp.setdefault(r, {"x0": vx, "x1": vx, "y0": vy0, "y1": vy1,
                                "nh": 0, "nv": 0})
        d["x0"] = min(d["x0"], vx);  d["x1"] = max(d["x1"], vx)
        d["y0"] = min(d["y0"], vy0); d["y1"] = max(d["y1"], vy1)
        d["nv"] += 1

    out: List[Tuple[float, float, float, float]] = []
    for d in comp.values():
        if d["nh"] < 2 or d["nv"] < 2:
            continue
        x0, y0, x1, y1 = d["x0"], d["y0"], d["x1"], d["y1"]
        if (x1 - x0) < 30.0 or (y1 - y0) < 20.0:
            continue
        pad = 1.0
        out.append((max(0.0, x0 - pad), max(0.0, y0 - pad),
                    min(page_w, x1 + pad), min(page_h, y1 + pad)))
    return out


def _trim_paragraph_rows(
    grid: List[List[Optional[str]]],
    bbox: Tuple[float, float, float, float],
) -> Tuple[List[List[Optional[str]]], Tuple[float, float, float, float]]:
    if not grid:
        return grid, bbox

    def _looks_like_paragraph(row: List[Optional[str]]) -> bool:
        non_empty = [c.strip() for c in row if c and str(c).strip()]
        if not non_empty:
            return False
        long_cells = sum(1 for c in non_empty if len(c) >= 8)
        if long_cells * 2 >= len(non_empty):
            return True
        if len(non_empty) <= 3 and any(
            c.endswith((".", ",", ";", ":")) for c in non_empty
        ):
            return True
        return False

    def _is_empty(row: List[Optional[str]]) -> bool:
        return not any(c and str(c).strip() for c in row)

    n_top = 0
    n_bot = 0
    rows = list(grid)
    while rows and (_is_empty(rows[0]) or _looks_like_paragraph(rows[0])):
        rows.pop(0)
        n_top += 1
    while rows and (_is_empty(rows[-1]) or _looks_like_paragraph(rows[-1])):
        rows.pop()
        n_bot += 1

    if not rows:
        return grid, bbox
    if n_top == 0 and n_bot == 0:
        return grid, bbox

    orig_n = len(grid)
    row_h = (bbox[3] - bbox[1]) / max(1, orig_n)
    new_y0 = bbox[1] + n_top * row_h
    new_y1 = bbox[3] - n_bot * row_h
    return rows, (bbox[0], new_y0, bbox[2], new_y1)


def _merge_row_tables(
    candidates,
    page,
    page_w: float,
    page_h: float,
):
    if not candidates:
        return []

    singles = []
    others = []
    for bbox, grid in candidates:
        if grid and len(grid) == 1 and grid[0] and len(grid[0]) >= 2:
            singles.append((bbox, grid))
        else:
            others.append((bbox, grid))

    groups = defaultdict(list)
    for bbox, grid in singles:
        key = (round(bbox[0] / 5) * 5, round(bbox[2] / 5) * 5)
        groups[key].append((bbox, grid))

    result = list(others)
    for key, members in groups.items():
        members.sort(key=lambda x: x[0][1])

        chains = [[members[0]]]
        for entry in members[1:]:
            prev = chains[-1][-1]
            prev_h = prev[0][3] - prev[0][1]
            gap = entry[0][1] - prev[0][3]
            if gap < max(prev_h * 3.0, 30.0):
                chains[-1].append(entry)
            else:
                chains.append([entry])

        for chain in chains:
            x0 = min(e[0][0] for e in chain)
            y0 = min(e[0][1] for e in chain)
            x1 = max(e[0][2] for e in chain)
            y1 = max(e[0][3] for e in chain)
            merged_grid = []
            for _, g in chain:
                merged_grid.extend(g)
            n_rows_merged = len(merged_grid)
            n_cols_merged = len(merged_grid[0]) if merged_grid else 0
            row_h = max(8.0, max((c[0][3] - c[0][1]) for c in chain))

            do_expand = True
            if len(chain) == 1:
                bb = chain[0][0]
                if (bb[3] - bb[1]) > 30.0 or n_cols_merged < 3:
                    do_expand = False

            expanded_y0 = max(0.0, y0 - row_h * 5.0)
            if len(chain) >= 2:
                expanded_x0 = max(0.0, x0 - 70.0)
            else:
                expanded_x0 = x0
            expanded_bbox = (expanded_x0, expanded_y0, x1, y1)
            if do_expand:
                n_curves = 0
                for c in (page.curves or []):
                    try:
                        cx = (float(c["x0"]) + float(c["x1"])) / 2
                        cy = (float(c["top"]) + float(c["bottom"])) / 2
                    except (KeyError, ValueError, TypeError):
                        continue
                    if (expanded_bbox[0] <= cx <= expanded_bbox[2]
                            and expanded_bbox[1] <= cy <= expanded_bbox[3]):
                        n_curves += 1
                        if n_curves >= 5:
                            do_expand = False
                            break

            best_bbox = None
            best_grid = None
            best_score = (n_rows_merged, n_cols_merged) if n_rows_merged >= 2 else (0, 0)

            if do_expand:
                strategies = [
                    {"vertical_strategy": "text",
                     "horizontal_strategy": "lines",
                     "intersection_tolerance": 5},
                    {"vertical_strategy": "text",
                     "horizontal_strategy": "text",
                     "intersection_tolerance": 5},
                ]
                try:
                    sub = page.within_bbox(_clamp_bbox(expanded_bbox, page_w, page_h))
                except Exception:
                    sub = None
                if sub is not None:
                    for s in strategies:
                        try:
                            alt_tables = sub.find_tables(s)
                        except Exception:
                            alt_tables = []
                        for at in alt_tables:
                            try:
                                at_bbox = tuple(float(v) for v in at.bbox)
                                at_band, at_body = _table_grid_and_band(at)
                            except Exception:
                                continue
                            if not _valid_bbox(at_bbox) or not at_body:
                                continue
                            if not (at_bbox[1] <= y0 + row_h and at_bbox[3] >= y1 - row_h):
                                continue
                            # Only the row-aligned body is trimmed: the header band is
                            # headings, and its long cells would read as a paragraph. It
                            # stays while the row it was taken from (row 0) stays.
                            body, at_bbox = _trim_paragraph_rows(at_body, at_bbox)
                            keeps_row0 = bool(body) and body[0] is at_body[0]
                            at_grid = [*at_band, *body] if keeps_row0 else body
                            trimmed = _trim_empty_rows_cols(at_grid)
                            if not trimmed or not trimmed[0]:
                                continue
                            score = (len(trimmed), len(trimmed[0]))
                            if score[0] < max(2, n_rows_merged):
                                continue
                            if score[1] < 2:
                                continue
                            if score > best_score:
                                best_score = score
                                best_bbox = at_bbox
                                best_grid = at_grid

            if best_grid is not None and best_bbox is not None:
                final_bbox = (
                    min(best_bbox[0], x0),
                    min(best_bbox[1], y0),
                    max(best_bbox[2], x1),
                    max(best_bbox[3], y1),
                )
                result.append((final_bbox, best_grid))
                continue

            if len(chain) >= 2:
                result.append(((x0, y0, x1, y1), merged_grid))
            else:
                result.extend(chain)

    return result


def _rescue_columns_if_single(
    page,
    bbox: Tuple[float, float, float, float],
    grid,
    page_w: float,
    page_h: float,
):
    trimmed = _trim_empty_rows_cols(grid)
    if trimmed and trimmed[0] and len(trimmed[0]) >= 2:
        return grid

    try:
        n_curves = 0
        for c in (page.curves or []):
            try:
                cx = (float(c["x0"]) + float(c["x1"])) / 2
                cy = (float(c["top"]) + float(c["bottom"])) / 2
                if bbox[0] <= cx <= bbox[2] and bbox[1] <= cy <= bbox[3]:
                    n_curves += 1
                    if n_curves >= 5:
                        return grid
            except (KeyError, ValueError, TypeError):
                continue
    except Exception:
        pass

    def _try(settings):
        try:
            sub = page.within_bbox(_clamp_bbox(bbox, page_w, page_h))
            return _extract_table_by_words(sub, settings)
        except Exception:
            return None

    alt = _try({
        "vertical_strategy": "text",
        "horizontal_strategy": "lines",
        "intersection_tolerance": 5,
    })
    if not alt:
        alt = _try({
            "vertical_strategy": "text",
            "horizontal_strategy": "text",
            "intersection_tolerance": 5,
        })
    if not alt:
        return grid

    alt_trim = _trim_empty_rows_cols(alt)
    orig_cols = len(trimmed[0]) if (trimmed and trimmed[0]) else 0
    alt_cols = len(alt_trim[0]) if (alt_trim and alt_trim[0]) else 0
    return alt if alt_cols > orig_cols else grid


def _trim_empty_rows_cols(grid):
    if not grid or not grid[0]:
        return grid
    rows = [
        row for row in grid
        if any(c is not None and str(c).strip() for c in row)
    ]
    if not rows:
        return []
    n_cols = max(len(r) for r in rows)
    rows = [list(r) + [None] * (n_cols - len(r)) for r in rows]
    keep_cols = [
        ci for ci in range(n_cols)
        if any(r[ci] is not None and str(r[ci]).strip() for r in rows)
    ]
    if not keep_cols:
        return []
    return [[row[ci] for ci in keep_cols] for row in rows]


_CURRENCY_SIGNS = "$€£¥"
# 1,234.56 and 1.234,56 alike; "31," (a date) is not a figure.
_AMOUNT_RE = re.compile(r"\(?[-\u2212]?\d(?:[\d.,]*\d)?\)?%?")
_YEAR_RE = re.compile(r"\b(?:19|20)\d\d\b")
# A sign followed by its figure ("$ 2000"), unlike a header "2022" over a "$".
_SIGNED_AMOUNT_RE = re.compile(r"[$€£¥]\s*\(?[-\u2212]?\d")


def _is_amount(token: str, *, year_ok: bool = False) -> bool:
    return bool(_AMOUNT_RE.fullmatch(token)) and (year_ok or not _YEAR_RE.fullmatch(token))


def _merge_currency_columns(grid: list[list[str | None]]) -> list[list[str | None]]:
    """Join each column of bare currency signs to the amounts on its right.

    Statements that print "$" before the first figure in a row get a column for
    the sign, and the year header above it lands there too, one column from its
    figures: "2022" over "$", and "34,229" under nothing.
    """
    def text(cell: str | None) -> str:
        return str(cell).strip() if cell is not None else ""

    def holds_amount(cell: str | None, *, year_ok: bool = False) -> bool:
        return any(_is_amount(t, year_ok=year_ok) for t in text(cell).split())

    def years(cell: str | None) -> set[str]:
        return set(_YEAR_RE.findall(text(cell)))

    ci = 0
    while ci < (len(grid[0]) if grid else 0) - 1:
        signs = [text(r[ci]) for r in grid]
        bare = [len(c) == 1 and c in _CURRENCY_SIGNS for c in signs]
        # Beside a bare sign, "2000" is a figure, not a year.
        body = [holds_amount(r[ci + 1], year_ok=b) for r, b in zip(grid, bare)]
        # The sign and its figure must meet in one row, not come from two columns.
        paired = any(b and f for b, f in zip(bare, body))
        own_figure = any(
            _SIGNED_AMOUNT_RE.search(c)
            # Header cells name a period: "52 Weeks Ended August 29, 2021".
            or (holds_amount(c.strip(_CURRENCY_SIGNS + " \n")) and not years(c))
            for c in signs
        )
        # Header rows over both columns, compared together: two periods would end
        # up over one figure.
        sign_years = set().union(*(years(c) for c, f in zip(signs, body) if not f))
        figure_years = set().union(*(years(r[ci + 1]) for r, f in zip(grid, body) if not f))
        blocked = own_figure or bool(sign_years and figure_years and sign_years != figure_years)
        if paired and not blocked:
            for r in grid:
                parts = [text(r[ci]), text(r[ci + 1])]
                r[ci:ci + 2] = [" ".join(p for p in parts if p) or r[ci + 1]]
            continue
        ci += 1
    return grid


def _merge_table_currency_columns(region: LayoutRegion) -> None:
    before = _grid_to_text(region.table_grid)
    region.table_grid = _merge_currency_columns(region.table_grid)
    after = _grid_to_text(region.table_grid)
    if after == before:
        return
    # A table merged with a neighbour keeps that neighbour's text beside its grid.
    region.text = (
        region.text.replace(before, after) if region.text and before in region.text else after
    )


# Blank width (pt) that separates two statements set side by side.
_STATEMENT_GUTTER_MIN = 20.0
# A statement block needs this many lines of "label, then figures".
_STATEMENT_MIN_LINES = 5
_STATEMENT_MIN_SHARE = 0.2
# A statement's figure line carries a value for each of at least two periods.
_STATEMENT_MIN_FIGURES = 2
# Two lines are on one baseline when their centres are this close (pt); a gutter
# whose sides share this share of their lines is inside one table.
_STATEMENT_ROW_TOLERANCE = 1.5
_STATEMENT_ROW_SHARE = 0.6
# A label starts within this many points of its block's left edge.
_STATEMENT_LABEL_EDGE = 12.0
# A statement's title ends this far (pt) above its table, at most.
_STATEMENT_TITLE_REACH = 30.0


def _text_lines(words: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """``words`` grouped into text lines by their vertical centre, top to bottom."""
    lines: list[list[dict[str, Any]]] = []
    for w in sorted(words, key=lambda w: float(w["top"]) + float(w["bottom"])):
        mid = (float(w["top"]) + float(w["bottom"])) / 2.0
        last = lines[-1][-1] if lines else None
        height = float(w["bottom"]) - float(w["top"]) or 1.0
        if last is not None and abs(mid - (float(last["top"]) + float(last["bottom"])) / 2.0) < 0.6 * height:
            lines[-1].append(w)
        else:
            lines.append([w])
    return lines


def _statement_lines(words: list[dict[str, Any]]) -> int:
    """How far ``words`` read as a statement: the lesser of its label lines and figure lines.

    A label line opens with text at the block's left edge (labels wrap, so they
    need not share a line with their figures); a figure line holds at least two
    numbers, one per period, which a text column with one amount does not.
    """
    left = min(float(w["x0"]) for w in words)
    labels = figures = 0
    for ln in _text_lines(words):
        ordered = sorted(ln, key=lambda w: float(w["x0"]))
        first = ordered[0]
        if any(ch.isalpha() for ch in str(first["text"])) and float(first["x0"]) - left < _STATEMENT_LABEL_EDGE:
            labels += 1
        if sum(1 for w in ordered if _DATA_NUMBER.match(str(w["text"]).strip())) >= _STATEMENT_MIN_FIGURES:
            figures += 1
    return min(labels, figures)


def _rows_line_up(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> bool:
    """True when most lines of the smaller side sit on a baseline of the other side.

    Two column groups of one table share their rows; two statements have rows
    of their own, so their baselines drift apart.
    """
    def centres(ws: list[dict[str, Any]]) -> list[float]:
        return [
            sum((float(w["top"]) + float(w["bottom"])) / 2.0 for w in ln) / len(ln) for ln in _text_lines(ws)
        ]

    a, b = centres(left), centres(right)
    small, large = (a, b) if len(a) <= len(b) else (b, a)
    hits = sum(1 for y in small if any(abs(y - z) <= _STATEMENT_ROW_TOLERANCE for z in large))
    return hits >= _STATEMENT_ROW_SHARE * len(small)


def _statement_cut(
    words: list[dict[str, Any]],
    x0: float,
    x1: float,
    titles: list[tuple[float, float]],
) -> tuple[float, float] | None:
    """The blank band between two side-by-side statements, if the words show one.

    The band must run the full height of the words. Each side must read as a
    statement of its own: lines that open with a label and carry figures for at
    least two periods, under a title of its own (``titles`` are the x-spans of
    the text set apart above the table, never the table's own first row), and
    with rows of its own. A table whose columns are far apart has one title, or
    none, and its rows run across the gutter, so it is not cut.
    """
    spans = sorted((float(w["x0"]), float(w["x1"])) for w in words)
    reach = spans[0][1]
    for lo, hi in spans[1:]:
        if lo - reach >= _STATEMENT_GUTTER_MIN:
            left = [w for w in words if (float(w["x0"]) + float(w["x1"])) / 2.0 <= reach]
            right = [w for w in words if (float(w["x0"]) + float(w["x1"])) / 2.0 >= lo]
            wide = x1 - x0
            left_edge = min(float(w["x0"]) for w in left)
            right_edge = min(float(w["x0"]) for w in right)
            if (
                reach - x0 >= _STATEMENT_MIN_SHARE * wide
                and x1 - lo >= _STATEMENT_MIN_SHARE * wide
                and any(abs(ta - left_edge) <= _STATEMENT_LABEL_EDGE and tb <= lo for ta, tb in titles)
                and any(abs(ta - right_edge) <= _STATEMENT_LABEL_EDGE and ta >= reach for ta, _ in titles)
                and _statement_lines(left) >= _STATEMENT_MIN_LINES
                and _statement_lines(right) >= _STATEMENT_MIN_LINES
                and not _rows_line_up(left, right)
            ):
                return reach, lo
        reach = max(reach, hi)
    return None


def _split_side_by_side_tables(
    regions: list[LayoutRegion],
    page: "Page | None",
    all_words: list[dict[str, Any]],
    page_w: float,
    page_h: float,
) -> list[LayoutRegion]:
    """Emit two statements set side by side as two tables.

    One grid over both would join unrelated rows and give the right-hand
    statement the left one's column headings. A part's grid must keep the
    words in its box (``_GRID_MIN_WORD_COVERAGE``), or the table stays whole.
    Once a table is cut, each statement's title is read right before its own
    table; no other region moves, so the page's reading order is kept.
    """
    if page is None or not all_words:
        return regions

    def _pieces(
        bbox: tuple[float, float, float, float], titles: list[tuple[float, float]], depth: int = 0,
    ) -> list[tuple[float, float, float, float]]:
        words = [w for w in all_words if str(w.get("text", "")).strip() and _word_center_in_bbox(w, bbox)]
        if depth > 3 or len(words) < 2 * _STATEMENT_MIN_LINES:
            return [bbox]
        cut = _statement_cut(words, bbox[0], bbox[2], titles)
        if cut is None:
            return [bbox]
        a, b = cut
        out: list[tuple[float, float, float, float]] = []
        for part in ((bbox[0], bbox[1], a, bbox[3]), (b, bbox[1], bbox[2], bbox[3])):
            out.extend(_pieces(part, titles, depth + 1))
        return out

    result: list[LayoutRegion] = []
    placed: set[int] = set()  # titles already put before their part
    for r in regions:
        if id(r) in placed:
            continue
        # a model grid is never re-read from the page (table_hybrid_emit)
        if r.type != LayoutRegionType.TABLE or not r.table_grid or r.from_model or r.from_model_grid:
            result.append(r)
            continue
        title_regions = [
            o for o in regions
            if o.type == LayoutRegionType.TEXT and r.bbox[1] - _STATEMENT_TITLE_REACH <= o.bbox[3] <= r.bbox[1] + 2.0
            and o.bbox[0] < r.bbox[2] and o.bbox[2] > r.bbox[0]
        ]
        titles = [(float(o.bbox[0]), float(o.bbox[2])) for o in title_regions]
        boxes = _pieces(tuple(r.bbox), titles)  # type: ignore[arg-type]
        if len(boxes) < 2:
            result.append(r)
            continue
        parts: list[LayoutRegion] = []
        for box in boxes:
            grid, spans = _reextract_grid_and_spans(page, box, page_w, page_h)
            box_words = [w for w in all_words if _word_center_in_bbox(w, box)]
            if not grid or _grid_char_coverage(grid, box_words) < _GRID_MIN_WORD_COVERAGE:
                parts = []
                break
            parts.append(LayoutRegion(
                type=LayoutRegionType.TABLE, bbox=box, text=_grid_to_text(grid),
                table_grid=grid, table_row_spans=spans, font_size=r.font_size, is_bold=r.is_bold,
            ))
        if not parts:
            result.append(r)
            continue
        # Each title over a part leaves its place in the page order (the
        # columns above can put other text between the titles) and goes right
        # before that part. No other region moves.
        def _over(o: LayoutRegion, box: tuple[float, float, float, float]) -> bool:
            return box[0] <= (o.bbox[0] + o.bbox[2]) / 2.0 <= box[2]

        moved = [o for o in title_regions if any(_over(o, p.bbox) for p in parts)]
        result = [o for o in result if not any(o is m for m in moved)]
        placed.update(id(o) for o in moved)
        for p in parts:
            result.extend(o for o in moved if _over(o, p.bbox))
            result.append(p)
    return result


def _is_plausible_table(
    bbox,
    grid,
    page_w: float,
    page_h: float,
    image_bboxes,
) -> bool:
    x0, y0, x1, y1 = bbox
    bw, bh = x1 - x0, y1 - y0
    if bw <= 0 or bh <= 0:
        return False
    if bw > 0.85 * page_w and bh > 0.7 * page_h:
        return False
    trimmed = _trim_empty_rows_cols(grid)
    if not trimmed or len(trimmed) < 2 or len(trimmed[0]) < 2:
        return False
    existing = sum(1 for row in trimmed for c in row if c is not None)
    filled   = sum(1 for row in trimmed for c in row if c and str(c).strip())
    if existing <= 0:
        return False
    fill_ratio = filled / existing
    if fill_ratio < 0.5:
        n_rows = len(trimmed)
        col_fill = [
            sum(1 for row in trimmed if row[ci] and str(row[ci]).strip())
            for ci in range(len(trimmed[0]))
        ]
        dense_cols = [
            ci for ci, cf in enumerate(col_fill) if cf >= max(2, n_rows * 0.25)
        ]
        rescued = False
        if len(dense_cols) >= 2:
            d_total = n_rows * len(dense_cols)
            d_filled = sum(
                1 for row in trimmed for ci in dense_cols
                if row[ci] and str(row[ci]).strip()
            )
            if d_total > 0 and d_filled / d_total >= 0.5:
                rescued = True
        if not rescued:
            return False
    for ib in image_bboxes:
        if _overlap_ratio(bbox, ib) > 0.5:
            return False
    return True


# --------------------------------------------------------------------------- #
# Step 4: Images (unchanged from baseline)
# --------------------------------------------------------------------------- #

def _refine_image_bbox(pp_bbox, cv_blocks, all_words, page_w, page_h):
    clipped = _clamp_bbox(pp_bbox, page_w, page_h)
    if not _valid_bbox(clipped):
        return []
    refined = []
    for cv in cv_blocks:
        cv_w = cv[2] - cv[0]
        cv_h = cv[3] - cv[1]
        cv_area = max(1.0, cv_w * cv_h)
        words_in = [w for w in all_words if _word_center_in_bbox(w, cv)]
        if words_in:
            total_word_area = 0.0
            for w in words_in:
                try:
                    ww = max(0.0, float(w["x1"]) - float(w["x0"]))
                    wh = max(0.0, float(w["bottom"]) - float(w["top"]))
                    total_word_area += ww * wh
                except (KeyError, ValueError, TypeError):
                    continue
            if total_word_area / cv_area > 0.10:
                continue
        ix0 = max(clipped[0], cv[0])
        iy0 = max(clipped[1], cv[1])
        ix1 = min(clipped[2], cv[2])
        iy1 = min(clipped[3], cv[3])
        if ix1 - ix0 < 5 or iy1 - iy0 < 5:
            continue
        inter_area = (ix1 - ix0) * (iy1 - iy0)
        if inter_area / cv_area < 0.3:
            continue
        refined.append((ix0, iy0, ix1, iy1))
    return refined if refined else [clipped]


def _trim_image_text_margins(bbox, all_words):
    x0, y0, x1, y1 = bbox
    bh = y1 - y0
    if bh <= 0:
        return bbox

    rows = []
    for w in all_words:
        try:
            wx0 = float(w["x0"]); wx1 = float(w["x1"])
            wt = float(w["top"]); wb = float(w["bottom"])
        except (KeyError, ValueError, TypeError):
            continue
        wcx = (wx0 + wx1) / 2.0
        if wcx < x0 or wcx > x1:
            continue
        if wb <= y0 or wt >= y1:
            continue
        rows.append((wt, wb))
    if not rows:
        return bbox

    rows.sort()
    lines = []
    for wt, wb in rows:
        if lines and wt <= lines[-1][1] + 1.0:
            lt, lb = lines[-1]
            lines[-1] = (min(lt, wt), max(lb, wb))
        else:
            lines.append((wt, wb))

    new_y0, new_y1 = y0, y1
    max_trim = bh * 0.35

    for lt, lb in lines:
        line_h = max(1.0, lb - lt)
        if lt > new_y0 + max_trim:
            break
        if lt <= new_y0 + line_h * 1.5:
            new_y0 = lb
        else:
            break

    for lt, lb in reversed(lines):
        line_h = max(1.0, lb - lt)
        if lb < new_y1 - max_trim:
            break
        if lb >= new_y1 - line_h * 1.5:
            new_y1 = lt
        else:
            break

    if new_y1 - new_y0 < 5.0:
        return bbox
    return (x0, new_y0, x1, new_y1)


def _split_region_by_gutters(img_rgb, scale, bbox, text_rows, depth=0, min_dim=40.0):
    if img_rgb is None or depth > 8:
        return [bbox]
    H, W = img_rgb.shape[:2]
    x0 = max(0, int(round(bbox[0] * scale)))
    y0 = max(0, int(round(bbox[1] * scale)))
    x1 = min(W, int(round(bbox[2] * scale)))
    y1 = min(H, int(round(bbox[3] * scale)))
    if x1 - x0 < 4 or y1 - y0 < 4:
        return [bbox]

    gray = cv2.cvtColor(img_rgb[y0:y1, x0:x1], cv2.COLOR_RGB2GRAY)
    nonwhite = (gray < 245).astype(np.float32)
    gutter_px = max(4, int(round(6 * scale / 1.389)))

    def _interior_gutters(profile, base_px):
        guts = []
        in_g = False
        gs = 0
        n = len(profile)
        for i in range(n):
            white = profile[i] < 0.01
            if white and not in_g:
                in_g = True; gs = i
            elif not white and in_g:
                in_g = False
                if i - gs >= gutter_px and gs > 0:
                    guts.append((gs, i))
        return [((base_px + a) / scale, (base_px + b) / scale) for a, b in guts]

    rowprof = nonwhite.mean(axis=1)
    for (tt, tb) in text_rows:
        a = int(round(tt * scale)) - y0
        b = int(round(tb * scale)) - y0
        a = max(0, a); b = min(len(rowprof), b)
        if b > a:
            rowprof[a:b] = 0.0
    h_gutters = _interior_gutters(rowprof, y0)

    colprof = nonwhite.mean(axis=0)
    v_gutters = _interior_gutters(colprof, x0)

    prefer_h = (depth % 2 == 0)
    if prefer_h and not h_gutters and v_gutters:
        prefer_h = False
    elif not prefer_h and not v_gutters and h_gutters:
        prefer_h = True

    if prefer_h and h_gutters:
        segs = []
        prev = bbox[1]
        for (ga, gb) in h_gutters:
            segs.append((prev, ga))
            prev = gb
        segs.append((prev, bbox[3]))
        out = []
        for (sa, sb) in segs:
            if sb - sa < min_dim:
                continue
            out.extend(_split_region_by_gutters(
                img_rgb, scale, (bbox[0], sa, bbox[2], sb),
                text_rows, depth + 1, min_dim,
            ))
        return out if out else [bbox]

    if v_gutters:
        segs = []
        prev = bbox[0]
        for (ga, gb) in v_gutters:
            segs.append((prev, ga))
            prev = gb
        segs.append((prev, bbox[2]))
        out = []
        for (sa, sb) in segs:
            if sb - sa < min_dim:
                continue
            out.extend(_split_region_by_gutters(
                img_rgb, scale, (sa, bbox[1], sb, bbox[3]),
                text_rows, depth + 1, min_dim,
            ))
        return out if out else [bbox]

    return [bbox]


def _tighten_to_content(img_rgb, scale, bbox):
    if img_rgb is None:
        return bbox
    H, W = img_rgb.shape[:2]
    x0 = max(0, int(round(bbox[0] * scale)))
    y0 = max(0, int(round(bbox[1] * scale)))
    x1 = min(W, int(round(bbox[2] * scale)))
    y1 = min(H, int(round(bbox[3] * scale)))
    if x1 - x0 < 2 or y1 - y0 < 2:
        return bbox
    gray = cv2.cvtColor(img_rgb[y0:y1, x0:x1], cv2.COLOR_RGB2GRAY)
    mask = (gray < 245)
    ys, xs = np.where(mask)
    if len(ys) == 0:
        return None
    nx0 = (x0 + int(xs.min())) / scale
    nx1 = (x0 + int(xs.max()) + 1) / scale
    ny0 = (y0 + int(ys.min())) / scale
    ny1 = (y0 + int(ys.max()) + 1) / scale
    return (nx0, ny0, nx1, ny1)


# Charts carry a few dozen labels at most; a sparse, rect-heavy block with
# more words than this is an unruled table or a form.
_FIGURE_MAX_WORDS = 60
_PROSE_LINE_MIN_CHARS = 20
_PROSE_MIN_LINES = 3
_PROSE_MIN_SHARE = 0.6


def _is_framed_prose(words: list[dict[str, Any]]) -> bool:
    """True when most of a block's text is in prose-length lines.

    A bordered text box is sparse and full of rects, so it passes the vector
    figure tests; chart text, by contrast, is short runs (ticks, legend keys)
    split apart by wide gaps. Measured in characters so unspaced CJK lines count.
    """
    if not words:
        return False
    lines, _ = _group_words_into_lines(words)
    sizes = [sum(len(str(w.get("text", ""))) for w in ln) for ln in lines]
    long_lines = [n for n in sizes if n >= _PROSE_LINE_MIN_CHARS]
    return (
        len(long_lines) >= _PROSE_MIN_LINES
        and sum(long_lines) >= _PROSE_MIN_SHARE * sum(sizes)
    )


def _detect_images(page, raster_getter, block_boxes, existing, all_words):
    regions = []

    page_w = float(page.width)
    page_h = float(page.height)

    try:
        page_images = page.images or []
    except Exception:
        page_images = []

    embedded = []
    for im in page_images:
        try:
            bbox = (
                float(im["x0"]),
                float(im["top"]),
                float(im["x1"]),
                float(im["bottom"]),
            )
        except (KeyError, ValueError, TypeError):
            continue
        if not _valid_bbox(bbox):
            continue
        bw = bbox[2] - bbox[0]
        bh = bbox[3] - bbox[1]
        if bw < 20 or bh < 20:
            continue
        if bw >= 0.9 * page_w and bh >= 0.9 * page_h:
            continue
        embedded.append(bbox)

    clamped = [_clamp_bbox(b, page_w, page_h) for b in embedded]
    n_emb = len(clamped)
    parent = list(range(n_emb))

    def _find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n_emb):
        for j in range(i + 1, n_emb):
            if _overlap_ratio(clamped[i], clamped[j]) > 0.15:
                ri, rj = _find(i), _find(j)
                if ri != rj:
                    parent[ri] = rj

    clusters = {}
    for i in range(n_emb):
        clusters.setdefault(_find(i), []).append(i)

    text_rows = []
    for w in all_words:
        try:
            text_rows.append((float(w["top"]), float(w["bottom"])))
        except (KeyError, ValueError, TypeError):
            continue

    candidate_bboxes = []
    for members in clusters.values():
        if len(members) >= 2:
            ux0 = min(clamped[m][0] for m in members)
            uy0 = min(clamped[m][1] for m in members)
            ux1 = max(clamped[m][2] for m in members)
            uy1 = max(clamped[m][3] for m in members)
            union = (ux0, uy0, ux1, uy1)
            try:
                img_rgb, scale = raster_getter()
            except Exception:
                img_rgb, scale = None, 1.0
            tiles = _split_region_by_gutters(
                img_rgb, scale, union, text_rows,
            )
            for t in tiles:
                tight = _tighten_to_content(img_rgb, scale, t) if img_rgb is not None else t
                if tight is None:
                    continue
                if _valid_bbox(tight) and (tight[2] - tight[0]) >= 20 and (tight[3] - tight[1]) >= 20:
                    candidate_bboxes.append(tight)
        else:
            m = members[0]
            src = embedded[m]
            out_of_bounds = (
                src[0] < -1.0 or src[1] < -1.0
                or src[2] > page_w + 1.0 or src[3] > page_h + 1.0
            )
            if out_of_bounds:
                refined = _refine_image_bbox(
                    src, block_boxes, all_words, page_w, page_h,
                )
            else:
                refined = [clamped[m]]
            for rb in refined:
                tr = _trim_image_text_margins(rb, all_words)
                if tr is not None and _valid_bbox(tr):
                    rb = tr
                candidate_bboxes.append(rb)

    for r_bbox in candidate_bboxes:
        if any(_overlap_ratio(r_bbox, r.bbox) > 0.5 for r in existing):
            continue
        if any(_overlap_ratio(r_bbox, r.bbox) > 0.5 for r in regions):
            continue
        regions.append(LayoutRegion(
            type=LayoutRegionType.IMAGE,
            bbox=r_bbox,
        ))

    try:
        vector_objects = (
            list(page.lines or [])
            + list(page.rects or [])
            + list(page.curves or [])
        )
    except Exception:
        vector_objects = []

    for box in block_boxes:
        if any(_overlap_ratio(box, r.bbox) > 0.5 for r in regions + existing):
            continue
        # A text block that also spans a detected table must be judged on what lies
        # outside the table: the table's sparse cells and row-shading rects otherwise
        # make the block look like a chart, and the IMAGE then swallows text and table.
        tables_in = [
            r.bbox for r in existing
            if r.type == LayoutRegionType.TABLE and _overlap_ratio(r.bbox, box) > 0.5
        ]

        def _in_table(obj: dict[str, Any], tables_in: list[Any] = tables_in) -> bool:
            return any(_word_center_in_bbox(obj, t) for t in tables_in)

        area = (box[2] - box[0]) * (box[3] - box[1])
        area -= sum(_overlap_ratio(t, box) * (t[2] - t[0]) * (t[3] - t[1]) for t in tables_in)
        if area < 4000:
            continue
        words_in = [
            w for w in all_words
            if _word_center_in_bbox(w, box) and not _in_table(w)
        ]
        total_word_area = 0.0
        for w in words_in:
            try:
                ww = max(0.0, float(w["x1"]) - float(w["x0"]))
                wh = max(0.0, float(w["bottom"]) - float(w["top"]))
                total_word_area += ww * wh
            except (KeyError, ValueError, TypeError):
                continue
        word_density = total_word_area / area

        if (word_density > 0.30 or len(words_in) >= _FIGURE_MAX_WORDS
                or _is_framed_prose(words_in)):
            continue

        n_vectors = 0
        for v in vector_objects:
            if not _word_center_in_bbox(v, box) or _in_table(v):
                continue
            try:
                vw = float(v["x1"]) - float(v["x0"])
                vh = float(v["bottom"]) - float(v["top"])
            except (KeyError, ValueError, TypeError):
                continue
            if vh < 3.0 and vw > 5.0 and vw > vh * 2.0:
                continue
            n_vectors += 1

        is_figure = False
        if n_vectors >= 15:
            is_figure = True
        elif n_vectors >= 5 and word_density < 0.20:
            is_figure = True
        else:
            if word_density < 0.10 and n_vectors == 0:
                img_rgb, scale = raster_getter()
                density = _ink_density(img_rgb, box, scale)
                if density >= 0.05:
                    is_figure = True

        if is_figure:
            regions.append(LayoutRegion(
                type=LayoutRegionType.IMAGE,
                bbox=box,
            ))

    return regions


# --------------------------------------------------------------------------- #
# Step 5: Text / List
# --------------------------------------------------------------------------- #

def _classify_text_blocks(
    block_boxes,
    higher_priority,
    all_words,
    gutter_x: Optional[float] = None,
    *,
    exclusive_words: bool = False,
):
    """Text regions from the native blocks. Each block takes the words whose centre it holds, so two blocks that overlap
    (a column of rotated margin text inside a wide paragraph block) both emit the same words. With *exclusive_words* a
    word goes only to the smallest block that holds its centre; the modes that existed before keep the old behaviour."""
    regions = []

    kept = []
    for box in block_boxes:
        covered_by = [r for r in higher_priority if _overlap_ratio(box, r.bbox) > 0.5]
        words = [w for w in all_words if _word_center_in_bbox(w, box)]
        if not words:
            continue
        # Text printed over a picture survives as its own region; only
        # label-sized text may be left to the image (see _image_text_merge_allowed).
        if any(
            r.type != LayoutRegionType.IMAGE or len(words) <= _IMAGE_LABEL_MAX_WORDS
            for r in covered_by
        ):
            continue
        kept.append((box, words))

    if exclusive_words:
        def area(b: tuple[float, float, float, float]) -> float:
            return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])

        owner: dict[int, int] = {}
        for i, (box, words) in enumerate(kept):
            for w in words:
                j = owner.get(id(w))
                if j is None or area(box) < area(kept[j][0]):
                    owner[id(w)] = i
        kept = [(box, [w for w in words if owner[id(w)] == i]) for i, (box, words) in enumerate(kept)]

    for box, words in kept:
        if not words:
            continue
        tables = [
            r.bbox for r in higher_priority
            if r.type == LayoutRegionType.TABLE and _overlap_ratio(r.bbox, box) > 0
        ]
        for part in _split_words_around_tables(words, tables):
            regions.extend(_text_regions_from_words(part, gutter_x))

    return regions


def _split_words_around_tables(
    words: list[dict[str, Any]],
    tables: list[tuple[float, float, float, float]],
) -> list[list[dict[str, Any]]]:
    """Drop words inside detected tables and split the rest into the bands
    above, beside and below them.

    A native text block is built from every word on the page, so one that
    spans a table would otherwise enclose it, and ``_resolve_overlaps`` would
    then discard the table as a false positive inside prose.
    """
    if not tables:
        return [words]
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for w in words:
        if any(_word_center_in_bbox(w, t) for t in tables):
            continue
        cy = (float(w["top"]) + float(w["bottom"])) / 2.0
        cx = (float(w["x0"]) + float(w["x1"])) / 2.0
        band = sum(cy > t[3] for t in tables)
        beside = tuple(
            (i, cx < t[0]) for i, t in enumerate(tables) if t[1] <= cy <= t[3]
        )
        groups.setdefault((band, beside), []).append(w)
    return list(groups.values())


def _text_regions_from_words(
    words: list[dict[str, Any]], gutter_x: Optional[float] = None,
) -> list[LayoutRegion]:
    regions: list[LayoutRegion] = []
    lines, _ = _group_words_into_lines(words, gutter_x=gutter_x)
    if not lines:
        return regions

    runs = [
        (run_type, piece)
        for run_type, run_lines in _split_lines_into_runs(lines)
        for piece in (_split_at_inner_headings(run_lines) if run_type != "list" else [run_lines])
    ]

    for run_type, run in runs:
        run_lines = run
        trailing: list[list[dict[str, Any]]] = []
        if run_type != "list":
            head, run_lines, trailing = _split_headings(run)
            if head:
                region = _text_region([head], heading=True)
                if region is not None:
                    regions.append(region)
        if not run_lines:
            regions.extend(r for r in (_text_region(trailing, heading=True),) if trailing and r)
            continue
        if run_type == "list":
            items = _extract_list_items(run_lines)
            if len(items) >= 2:
                region = _text_region(run_lines)
                if region is not None:
                    region.type = LayoutRegionType.LIST
                    region.list_items = items
                    regions.append(region)
                continue
        region = _text_region(run_lines, heading=_is_numbered_heading_line(run_lines))
        if region is not None:
            regions.append(region)
        if trailing:
            region = _text_region(trailing, heading=True)
            if region is not None:
                regions.append(region)
    return regions


# A section heading set on the first line of a paragraph: filings number their
# parts, items and notes, and set other headings bold or larger than the text below.
_NUMBERED_HEADING_RE = re.compile(
    r"^(?:PART\s+[IVX]+\b|ITEM\s+\d+[A-Z]?\b|NOTE\s+\d+\b)", re.IGNORECASE
)
_HEADING_LINE_MAX_CHARS = 160


def _line_text(line: list[dict[str, Any]]) -> str:
    return " ".join(w["text"] for w in line).strip()


def _is_bold_word(word: dict[str, Any]) -> bool:
    return "bold" in str(word.get("fontname", "")).lower()


def _mean_size(words: list[dict[str, Any]]) -> float:
    sizes = [float(w["size"]) for w in words if w.get("size") is not None]
    return sum(sizes) / len(sizes) if sizes else 0.0


# What may close the line before a heading: a sentence end, a list or a parenthesis.
_SENTENCE_END = (".", ":", ";", ")", "”", '"')


def _split_at_inner_headings(run_lines: list[list[dict[str, Any]]]) -> list[list[list[dict[str, Any]]]]:
    """Cut a run before each numbered heading set on one of its middle lines.

    A 10-K's "Item 8. Financial Statements and Supplementary Data." can sit between two
    paragraphs of one text run; left there, the item never opens a section. A middle
    line counts only when the line before it ends a sentence and its title starts with
    a capital, so a reference that wraps ("... discussed in\nItem 7 of this report")
    stays in its paragraph.
    """
    pieces: list[list[list[dict[str, Any]]]] = [[]]
    for i, line in enumerate(run_lines):
        if i > 0 and pieces[-1] and _is_inner_heading(line, run_lines[i - 1]):
            pieces.append([])
        pieces[-1].append(line)
    return [p for p in pieces if p]


def _is_numbered_title(text: str) -> bool:
    """A numbered title, not a reference to one: "Item 7. Management's ...",
    "NOTE 5 DEBT" or a bare "PART II", but not "Note 5 shows that ..."."""
    match = _NUMBERED_HEADING_RE.match(text)
    if not match or len(text) > _HEADING_LINE_MAX_CHARS:
        return False
    rest = text[match.end():].strip()
    title = rest.lstrip(".:-–— ")
    if not title:
        return True
    if title != rest:  # set off by a separator; "Item 6. [Reserved]" is a title too
        return title.lstrip("[(\"'“‘")[:1].isupper()
    return title.isupper()  # run straight on: only an all-caps title


def _is_inner_heading(line: list[dict[str, Any]], previous: list[dict[str, Any]]) -> bool:
    return _is_numbered_title(_line_text(line)) and _line_text(previous).endswith(_SENTENCE_END)


def _is_numbered_heading_line(run_lines: list[list[dict[str, Any]]]) -> bool:
    if len(run_lines) != 1:
        return False
    return _is_numbered_title(_line_text(run_lines[0]))


_RUN_IN_TITLE_MAX_WORDS = 16
_SHORT_BLOCK_LINES = 4


def _split_headings(
    run_lines: list[list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]], list[list[dict[str, Any]]]]:
    """Split a text run into (heading words, body lines, trailing heading line).

    The heading is the run's first line when it stands as one, or the numbered
    title a paragraph runs on from ("Item 1. Business. 3M Company was ...").
    The trailing heading is a numbered line closing a short block ("... PART I").
    """
    lines = list(run_lines)
    trailing: list[list[dict[str, Any]]] = []
    if 1 < len(lines) <= _SHORT_BLOCK_LINES and _is_numbered_heading_line(lines[-1:]):
        trailing = [lines.pop()]
    title = _run_in_title_length(lines[0]) if lines else 0
    if title:
        return lines[0][:title], [lines[0][title:], *lines[1:]], trailing
    if _opens_with_heading(lines):
        return lines[0], lines[1:], trailing
    return [], lines, trailing


def _run_in_title_length(line: list[dict[str, Any]]) -> int:
    """Words in a numbered title that the paragraph text continues on the same line."""
    if not _is_numbered_title(_line_text(line)):
        return 0
    # Skip the number itself ("Item 1." ends with a period too).
    for i, word in enumerate(line[2 : _RUN_IN_TITLE_MAX_WORDS], start=2):
        if str(word["text"]).endswith(".") and i + 1 < len(line):
            return i + 1
    return 0


def _opens_with_heading(run_lines: list[list[dict[str, Any]]]) -> bool:
    """Whether the first line of a multi-line run is a numbered heading of its own.

    Only numbered titles are split off: a bold or larger first line is as often a
    figure caption or a chart title, and splitting it moved captions away from their
    figures and let a grown paragraph swallow a table (OmniDocBench eval).
    """
    return len(run_lines) >= 2 and _is_numbered_title(_line_text(run_lines[0]))


def _text_region(
    run_lines: list[list[dict[str, Any]]], *, heading: bool = False
) -> Optional[LayoutRegion]:
    run_words = [w for ln in run_lines for w in ln]
    tight = _tight_bbox_from_words(run_words, pad=2.0)
    if tight is None:
        return None
    text = "\n".join(" ".join(w["text"] for w in ln) for ln in run_lines).strip()
    if not text:
        return None
    sized = [w for w in run_words if str(w.get("fontname", "")) != "_synthetic_bullet"]
    bold_count = sum(1 for w in run_words if _is_bold_word(w))
    return LayoutRegion(
        type=LayoutRegionType.TEXT,
        bbox=tight,
        text=text,
        font_size=_mean_size(sized),
        is_bold=bold_count > len(run_words) / 2,
        heading=heading,
    )


def _split_lines_into_runs(lines):
    if not lines:
        return []

    meta = []
    for line in lines:
        if not line:
            meta.append((False, 0.0))
            continue
        text = " ".join(w["text"] for w in line).strip()
        try:
            left_x = min(float(w["x0"]) for w in line)
        except (KeyError, ValueError, TypeError):
            left_x = 0.0
        is_marker = _LIST_PATTERN.match(text) is not None
        meta.append((is_marker, left_x))

    n = len(lines)
    if not any(m[0] for m in meta):
        return [("text", list(lines))]

    runs = []
    current = None

    for i in range(n):
        is_marker, lx = meta[i]
        if is_marker:
            if (current is not None and current[0] == "list"
                    and abs(lx - current[2]) <= 5.0):
                current[1].append(i)
            else:
                if current is not None:
                    runs.append(current)
                current = ["list", [i], lx]
        else:
            if current is not None and current[0] == "list":
                if lx >= current[2] + 2.0:
                    current[1].append(i)
                    continue
                runs.append(current)
                current = ["text", [i], None]
            elif current is not None and current[0] == "text":
                current[1].append(i)
            else:
                current = ["text", [i], None]

    if current is not None:
        runs.append(current)

    finalized = []
    for run in runs:
        rtype, idxs = run[0], run[1]
        if rtype == "list":
            n_markers = sum(1 for i in idxs if meta[i][0])
            if n_markers < 2:
                rtype = "text"
        if finalized and finalized[-1][0] == "text" and rtype == "text":
            finalized[-1] = ("text", finalized[-1][1] + idxs)
        else:
            finalized.append((rtype, idxs))

    return [(t, [lines[i] for i in idxs]) for t, idxs in finalized]


def _extract_list_items(run_lines):
    items = []
    current = None
    for line in run_lines:
        text = " ".join(w["text"] for w in line).strip()
        m = _LIST_PATTERN.match(text)
        if m is not None:
            if current is not None:
                items.append(current.strip())
            current = text[m.end():].strip()
        else:
            if current is not None:
                current = (current + " " + text).strip()
    if current is not None:
        items.append(current.strip())
    return [it for it in items if it]


def _group_words_into_lines(
    words,
    gutter_x: Optional[float] = None,
    gutter_gap_threshold: float = 8.0,
):
    """Group `words` into lines.

    Returns ``(final_lines, raw_line_ids)`` where ``raw_line_ids[i]`` is the
    y-band index that produced ``final_lines[i]`` (used to propagate ``wide``
    across horizontal-gap splits via ``_resolve_line_sides``).

    Two phases:
      1. Vertical grouping by y-center proximity (raw_lines).
      2. Within each raw_line, split into separate lines wherever the
         horizontal gap exceeds a threshold.

    When `gutter_x` is supplied, any gap that straddles the gutter uses a
    stricter threshold (`gutter_gap_threshold`, default 8 pt). This stops
    body words on opposite sides of a real column gutter (typically a
    15-25 pt gap) from being fused into the same line, while leaving wide
    headings (uniform small gaps across the page) intact.
    """
    if not words:
        return [], []
    ws = sorted(words, key=lambda w: (w["top"], w["x0"]))
    raw_lines = [[ws[0]]]
    for w in ws[1:]:
        prev = raw_lines[-1][-1]
        prev_cy = (prev["top"] + prev["bottom"]) / 2
        cur_cy = (w["top"] + w["bottom"]) / 2
        ref_h = min(prev["bottom"] - prev["top"], w["bottom"] - w["top"]) or 1
        if abs(cur_cy - prev_cy) < 0.5 * ref_h:
            raw_lines[-1].append(w)
        else:
            raw_lines.append([w])
    
    final_lines: List[List[Dict[str, Any]]] = []
    raw_line_ids: List[int] = []
    for raw_idx, line in enumerate(raw_lines):
        if len(line) <= 1:
            final_lines.append(line)
            raw_line_ids.append(raw_idx)
            continue
        line.sort(key=lambda w: w["x0"])
        avg_h = sum(
            max(1.0, float(w["bottom"]) - float(w["top"])) for w in line
        ) / len(line)
        gap_threshold = max(8.0, avg_h * 2.0)
        current = [line[0]]
        for w in line[1:]:
            gap = float(w["x0"]) - float(current[-1]["x1"])
            local_threshold = gap_threshold
            if gutter_x is not None:
                prev_cx = (
                    float(current[-1]["x0"]) + float(current[-1]["x1"])
                ) / 2.0
                cur_cx = (float(w["x0"]) + float(w["x1"])) / 2.0
                if prev_cx < gutter_x <= cur_cx:
                    # Crossing the gutter -- use stricter threshold so a
                    # real column gap (typically 15-25 pt) splits but a
                    # heading's uniform 2-5 pt word spacing does not.
                    local_threshold = min(local_threshold, gutter_gap_threshold)
            if gap > local_threshold:
                final_lines.append(current)
                raw_line_ids.append(raw_idx)
                current = [w]
            else:
                current.append(w)
        if current:
            final_lines.append(current)
            raw_line_ids.append(raw_idx)
    return final_lines, raw_line_ids


# --------------------------------------------------------------------------- #
# Step 6: Overlap resolution
# --------------------------------------------------------------------------- #

def _resolve_overlaps(
    regions,
    page=None,
    all_words=None,
    page_w=None,
    page_h=None,
    proximity=_PROXIMITY_MERGE_GAP,
    gutter_x: Optional[float] = None,
):
    """Fold overlapping or near-touching regions into single regions.

    Any overlap > 0 % between two regions in the *same column category*
    (left+left, right+right, wide+wide, or any+any on single-column pages)
    causes them to be merged. Cross-category overlaps (e.g. a left-column
    text against a wide table) are normally *kept as-is* -- they are real
    layout facts and shouldn't be collapsed. The same column-category
    gate applies to the proximity merge that follows.

    The column-category gate is RELAXED only for TABLE+TEXT pairs that are
    essentially touching (edge-to-edge gap <= ``_GUTTER_RELAX_GAP``), so
    column body text can merge with a wide table whose bbox barely sits on
    the other side of the gutter. All other type pairs must match column
    side even when overlapping or within ``proximity``."""

    def area(r):
        return max(0.0, r.bbox[2] - r.bbox[0]) * max(0.0, r.bbox[3] - r.bbox[1])

    def _compatible(r, a, gap: Optional[float] = None):
        # On single-column pages both sides resolve to "any" and the
        # column gate is a no-op, preserving the old unconditional merge
        # behaviour.
        # Plus: a LIST region only merges with another LIST. Stray text
        # or paragraph regions that overlap a list seed their own region
        # instead of being folded into it -- collapsing them would lose
        # the list_items structure. This LIST type gate is never relaxed.
        if (r.type == LayoutRegionType.LIST) != (a.type == LayoutRegionType.LIST):
            return False
        # A heading split off its paragraph opens a section; folding it back loses that.
        if r.heading or a.heading:
            return False
        if _evidence_table_kept_apart(r, a):
            return False
        # Same-column-side (gutter) gate; relaxed only for TABLE+TEXT
        # pairs within _GUTTER_RELAX_GAP (see _gutter_relax_merge_pair).
        if _gutter_relax_merge_pair(r, a, gap):
            return True
        return (_region_column_side(r, gutter_x, page_w)
                == _region_column_side(a, gutter_x, page_w))

    def _proximity_partner(r, accepted):
        best_idx = -1
        best_gap = None
        for i, a in enumerate(accepted):
            if r.from_model_grid or a.from_model_grid:
                continue
            hgap, vgap = _bbox_gap(r.bbox, a.bbox)
            gap = None
            if _x_projections_overlap(r.bbox, a.bbox) and 0.0 < vgap <= proximity:
                gap = vgap
            elif _y_projections_overlap(r.bbox, a.bbox) and 0.0 < hgap <= proximity:
                gap = hgap
            if gap is None:
                continue
            # _compatible sees the measured gap so it can relax the
            # column-side gate for near-touching pairs.
            if not _compatible(r, a, gap=gap):
                continue
            # A TABLE may not absorb (or be absorbed by) a substantial
            # non-TABLE neighbour via proximity alone. Table+table and
            # non-table+non-table pairs are unaffected.
            if not _table_proximity_neighbor_allowed(r, a):
                continue
            if not _image_text_merge_allowed(r, a):
                continue
            if _union_swallows_table(r, a, accepted):
                continue
            if best_gap is None or gap < best_gap:
                best_gap = gap
                best_idx = i
        return best_idx

    def _union_swallows_table(r: LayoutRegion, a: LayoutRegion, accepted: list[LayoutRegion]) -> bool:
        # Two text pieces beside a table can union into a box that encloses it,
        # and the enclosed table would then be dropped as a false positive.
        if LayoutRegionType.TABLE in (r.type, a.type):
            return False
        u = (min(r.bbox[0], a.bbox[0]), min(r.bbox[1], a.bbox[1]),
             max(r.bbox[2], a.bbox[2]), max(r.bbox[3], a.bbox[3]))
        return any(
            t.type == LayoutRegionType.TABLE
            and _overlap_ratio(t.bbox, u) >= 0.5
            and max(_overlap_ratio(t.bbox, r.bbox), _overlap_ratio(t.bbox, a.bbox)) < 0.5
            for t in accepted
        )

    dirty = set()  # id()s of regions produced or affected by a merge

    def _pass(input_regions):
        ordered = sorted(
            input_regions, key=lambda r: (_PRIORITY[r.type], -area(r))
        )
        accepted: List[LayoutRegion] = []
        changed = False
        for r in ordered:
            if area(r) <= 0:
                continue

            # Pick the best overlap partner. Overlapping bboxes pass
            # gap=0 into _compatible; the column-side gate is relaxed
            # only for TABLE+TEXT pairs. The LIST type gate can still
            # block here, and a TABLE may not absorb (or be absorbed by)
            # a large non-TABLE neighbour on a sliver of overlap -- see
            # _table_overlap_with_large_neighbor_allowed. Substantial
            # mutual overlap (one region mostly inside the other) is
            # unaffected and still merges.
            best_idx = -1
            best_ratio = 0.0
            for i, a in enumerate(accepted):
                if r.from_model_grid or a.from_model_grid:
                    continue  # a model grid is never merged: the page-pass check decides what to do with the overlap
                if not _compatible(r, a, gap=0.0):
                    continue
                if not _table_overlap_with_large_neighbor_allowed(r, a):
                    continue
                if not _image_text_merge_allowed(r, a):
                    continue
                if _union_swallows_table(r, a, accepted):
                    continue
                ov = _overlap_ratio(r.bbox, a.bbox)
                if ov > best_ratio:
                    best_ratio = ov
                    best_idx = i

            if best_idx != -1 and best_ratio > 0.0:
                partner = accepted[best_idx]
                # Normally the already-accepted ``partner`` is the
                # higher-priority region and remains the merge primary.
                # Exception: when a TABLE is almost entirely enclosed by
                # a TEXT region, the table is treated as a false positive
                # inside a larger text block -- the TEXT region becomes
                # the primary so the merged result is TEXT-typed and the
                # table_grid is discarded. Given the priority sort
                # (TABLE before TEXT), the contained-TABLE always lives
                # in ``accepted`` while ``r`` is the enclosing TEXT.
                if _table_contained_in_text(partner, r):
                    merged = _merge_regions(r, partner)
                else:
                    merged = _merge_regions(partner, r)
                dirty.add(id(merged))
                accepted[best_idx] = merged
                changed = True
                continue

            pidx = _proximity_partner(r, accepted)
            if pidx != -1:
                merged = _merge_regions(accepted[pidx], r)
                dirty.add(id(merged))
                accepted[pidx] = merged
                changed = True
                continue

            accepted.append(r)
        return accepted, changed

    current = list(regions)
    for _ in range(8):
        current, changed = _pass(current)
        if not changed:
            break

    cut_back: list[tuple[LayoutRegion, tuple[float, float, float, float]]] = []
    for i, r in enumerate(current):
        if id(r) in dirty:
            old_bbox = r.bbox
            current[i] = _reextract_region_payload(
                r, page, all_words, page_w, page_h, gutter_x=gutter_x,
            )
            if r.type == LayoutRegionType.TABLE and r.bbox != old_bbox and all_words:
                cut_back.append((r, old_bbox))

    # Words the table had absorbed and the grid does not hold become text again. Words that a
    # region still in the list owns (a list kept apart from the table) stay with that region.
    leftover: list[LayoutRegion] = []
    for table, old_bbox in cut_back:
        owners = [o.bbox for o in current if o is not table]
        words = [
            w for w in all_words
            if _word_center_in_bbox(w, old_bbox) and not _word_center_in_bbox(w, table.bbox)
            and not any(_word_center_in_bbox(w, ob) for ob in owners)
            and str(w.get("fontname", "")) != "_synthetic_bullet"
        ]
        if words:
            leftover.extend(_text_regions_from_words(words, gutter_x))

    return current + leftover


def _merge_regions(primary: LayoutRegion, other: LayoutRegion) -> LayoutRegion:
    new_bbox = (
        min(primary.bbox[0], other.bbox[0]),
        min(primary.bbox[1], other.bbox[1]),
        max(primary.bbox[2], other.bbox[2]),
        max(primary.bbox[3], other.bbox[3]),
    )

    new_text = primary.text or ""
    o_text = (other.text or "").strip()
    if o_text and o_text not in new_text:
        new_text = (new_text + ("\n" if new_text else "") + o_text).strip()

    if primary.type == LayoutRegionType.LIST and other.list_items:
        seen = set(primary.list_items)
        extra = [it for it in other.list_items if it not in seen]
        new_list_items = list(primary.list_items) + extra
    else:
        new_list_items = list(primary.list_items)

    new_image_data = primary.image_data
    if (primary.type == LayoutRegionType.IMAGE
            and new_image_data is not None
            and new_bbox != primary.bbox):
        new_image_data = None

    return LayoutRegion(
        type=primary.type,
        bbox=new_bbox,
        text=new_text,
        font_size=primary.font_size,
        is_bold=primary.is_bold,
        image_data=new_image_data,
        image_ext=primary.image_ext,
        table_grid=primary.table_grid,
        table_row_spans=primary.table_row_spans,
        list_items=new_list_items,
        from_model=primary.from_model,
        from_model_grid=primary.from_model_grid,
    )


def _reextract_region_payload(
    region, page, all_words, page_w, page_h,
    gutter_x: Optional[float] = None,
):
    if region.type == LayoutRegionType.TABLE:
        if page is None or region.from_model_grid:
            return region
        grid, own_bbox, spans = _reextract_table(page, region.bbox, page_w, page_h)
        if grid:
            region.table_grid = grid
            region.table_row_spans = spans
            region.text = _grid_to_text(grid)
            if own_bbox is not None:
                # The ruled grid left out what the overlap resolution had merged into the
                # region (a note below, text beside): the region shrinks to the grid, and
                # the caller emits the rest as text. Only then: otherwise the box stays.
                shrunk = (own_bbox[0], min(own_bbox[1], region.bbox[1]), own_bbox[2], own_bbox[3])
                if all_words and any(_word_center_in_bbox(w, region.bbox) and not _word_center_in_bbox(w, shrunk)
                                     for w in all_words):
                    region.bbox = shrunk
        return region

    if region.type in (LayoutRegionType.TEXT, LayoutRegionType.LIST):
        if not all_words:
            return region
        words = [w for w in all_words if _word_center_in_bbox(w, region.bbox)]
        if not words:
            return region
        lines, _ = _group_words_into_lines(words, gutter_x=gutter_x)
        if not lines:
            return region
        run_words = [w for ln in lines for w in ln]

        text = "\n".join(
            " ".join(w["text"] for w in ln) for ln in lines
        ).strip()
        if text:
            region.text = text

        sizes = [
            float(w["size"]) for w in run_words
            if w.get("size") is not None
            and str(w.get("fontname", "")) != "_synthetic_bullet"
        ]
        if sizes:
            region.font_size = sum(sizes) / len(sizes)
        bold_count = sum(
            1 for w in run_words
            if "bold" in str(w.get("fontname", "")).lower()
        )
        region.is_bold = bold_count > len(run_words) / 2

        if region.type == LayoutRegionType.LIST:
            items = _extract_list_items(lines)
            if items:
                region.list_items = items

    return region


# --------------------------------------------------------------------------- #
# Step 6.4: Fold chart furniture (axis labels / legends) into images
# --------------------------------------------------------------------------- #

_IMAGE_LABEL_GAP = 14.0          # max gap (pt) between a label and the image
_IMAGE_LABEL_MAX_AREA_RATIO = 0.25  # a satellite must not dwarf its image
# Axis titles, tick runs and legends are short; a longer block is body text
# that merely sits next to the image, and folding it in would drop it from
# the output (IMAGE blocks carry only pixels).
_IMAGE_LABEL_MAX_WORDS = 30


def _is_chart_satellite(
    label: LayoutRegion,
    image: LayoutRegion,
    gap_tol: float = _IMAGE_LABEL_GAP,
    image_area: Optional[float] = None,
) -> bool:
    if label.type not in (LayoutRegionType.TEXT, LayoutRegionType.LIST):
        return False
    if len((label.text or "").split()) > _IMAGE_LABEL_MAX_WORDS:
        return False

    a_lab = max(0.0, label.bbox[2] - label.bbox[0]) * max(0.0, label.bbox[3] - label.bbox[1])
    a_img = max(0.0, image.bbox[2] - image.bbox[0]) * max(0.0, image.bbox[3] - image.bbox[1])
    if image_area is not None:
        a_img = min(a_img, image_area)
    if a_img <= 0 or a_lab > _IMAGE_LABEL_MAX_AREA_RATIO * a_img:
        return False

    if _overlap_ratio(label.bbox, image.bbox) > 0.0:
        return True

    hgap, vgap = _bbox_gap(label.bbox, image.bbox)
    lcx = (label.bbox[0] + label.bbox[2]) / 2.0
    lcy = (label.bbox[1] + label.bbox[3]) / 2.0

    if (_x_projections_overlap(label.bbox, image.bbox)
            and vgap <= gap_tol
            and image.bbox[0] - gap_tol <= lcx <= image.bbox[2] + gap_tol):
        return True
    if (_y_projections_overlap(label.bbox, image.bbox)
            and hgap <= gap_tol
            and image.bbox[1] - gap_tol <= lcy <= image.bbox[3] + gap_tol):
        return True
    return False


def _absorb_labels_into_images(
    regions: List[LayoutRegion],
    page_w: float,
    page_h: float,
    gap_tol: float = _IMAGE_LABEL_GAP,
    gutter_x: Optional[float] = None,
    all_words: Optional[List[Dict[str, Any]]] = None,
) -> List[LayoutRegion]:
    """Fold chart furniture into IMAGE regions.

    On two-column pages, left- or right-column images only absorb labels
    on the same column side; wide (gutter-crossing) images may absorb any
    adjacent label. Single-column pages (``gutter_x`` is ``None``) keep
    the original unconditional merge behaviour. Column side uses
    ``_region_side`` (line-based for TEXT/LIST, bbox-based for IMAGE).
    """
    image_idx = [i for i, r in enumerate(regions)
                 if r.type == LayoutRegionType.IMAGE and not r.from_model]
    if not image_idx:
        return regions

    def _area(b):
        return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])

    line_meta = _build_line_side_meta(all_words, gutter_x)

    def _label_side_compatible(label: LayoutRegion, image: LayoutRegion) -> bool:
        if gutter_x is None:
            return True
        image_side = _region_side(image, gutter_x, page_w, line_meta)
        if image_side == "wide":
            return True
        return _region_side(label, gutter_x, page_w, line_meta) == image_side

    image_idx.sort(key=lambda i: -_area(regions[i].bbox))
    consumed: set = set()
    max_area = 0.95 * page_w * page_h

    for ii in image_idx:
        if ii in consumed:
            continue
        # Size satellites against the image as detected, not as grown by earlier
        # absorptions; otherwise each merge admits a larger neighbour and the
        # image snowballs over the surrounding paragraphs.
        own_area = _area(regions[ii].bbox)
        changed = True
        while changed:
            changed = False
            for ti, t in enumerate(regions):
                if ti == ii or ti in consumed:
                    continue
                if not _is_chart_satellite(t, regions[ii], gap_tol, own_area):
                    continue
                if not _label_side_compatible(t, regions[ii]):
                    continue
                grown = (
                    min(regions[ii].bbox[0], t.bbox[0]),
                    min(regions[ii].bbox[1], t.bbox[1]),
                    max(regions[ii].bbox[2], t.bbox[2]),
                    max(regions[ii].bbox[3], t.bbox[3]),
                )
                if _area(grown) > max_area:
                    continue
                regions[ii] = _merge_regions(regions[ii], t)
                consumed.add(ti)
                changed = True

    return [r for i, r in enumerate(regions) if i not in consumed]


# --------------------------------------------------------------------------- #
# Step 6.6: Detect page text left uncovered by region detection
# --------------------------------------------------------------------------- #
# Words whose centers fall outside every existing region are grouped into
# lines and emitted as standalone TEXT regions. Folding these into nearby
# regions (when appropriate) and absorbing tiny fragments is left to the
# downstream ``_resolve_overlaps`` (proximity merging) and
# ``_merge_small_text_regions`` passes -- this step only synthesizes the
# regions; it does not decide which ones survive on their own.
# --------------------------------------------------------------------------- #


def _stray_line_to_region(line):
    tight = _tight_bbox_from_words(line, pad=2.0)
    if tight is None:
        return None
    text = " ".join(w["text"] for w in line).strip()
    if not text:
        return None
    sizes = [
        float(w["size"]) for w in line
        if w.get("size") is not None
        and str(w.get("fontname", "")) != "_synthetic_bullet"
    ]
    avg_size = sum(sizes) / len(sizes) if sizes else 0.0
    bold_count = sum(
        1 for w in line if "bold" in str(w.get("fontname", "")).lower()
    )
    return LayoutRegion(
        type=LayoutRegionType.TEXT,
        bbox=tight,
        text=text,
        font_size=avg_size,
        is_bold=bold_count > len(line) / 2,
    )


def _detect_stray_text_regions(
    regions,
    all_words,
    gutter_x: Optional[float] = None,
):
    """Emit TEXT regions for page words not covered by ``regions``.

    ``gutter_x`` is forwarded to ``_group_words_into_lines`` so words on
    opposite sides of a column gutter are not fused into a single line.
    No proximity- or column-side-based merging into existing regions is
    performed here; that is the job of the downstream overlap-resolve
    and small-text-merge passes.
    """
    if not all_words:
        return regions

    real_words = [
        w for w in all_words
        if str(w.get("fontname", "")) != "_synthetic_bullet"
    ]
    if not real_words:
        return regions

    def _covered(w):
        return any(_word_center_in_bbox(w, r.bbox) for r in regions)

    stray_words = [w for w in real_words if not _covered(w)]
    if not stray_words:
        return regions

    stray_lines, _ = _group_words_into_lines(stray_words, gutter_x=gutter_x)

    out = list(regions)
    for line in stray_lines:
        if not line:
            continue
        new_region = _stray_line_to_region(line)
        if new_region is not None:
            out.append(new_region)
    return out


# --------------------------------------------------------------------------- #
# Step 7: Reading order
# --------------------------------------------------------------------------- #

def _reading_order(
    regions,
    page_w: float,
    page_h: float,
    gutter_x: Optional[float] = None,
    all_words: Optional[List[Dict[str, Any]]] = None,
):
    return _left_before_right(_reading_order_by_columns(regions, page_w, page_h, gutter_x, all_words))


def _left_before_right(regions: list[LayoutRegion]) -> list[LayoutRegion]:
    """Read side-by-side regions left first. A column block whose top is pulled
    up by a running header it absorbed otherwise sorts ahead of the column to
    its left, e.g. when column detection found no gutter."""
    out = list(regions)
    for _ in range(len(out)):
        swapped = False
        for k in range(len(out) - 1):
            a, b = out[k].bbox, out[k + 1].bbox
            v_overlap = min(a[3], b[3]) - max(a[1], b[1])
            h_overlap = min(a[2], b[2]) - max(a[0], b[0])
            if (b[0] < a[0]
                    and v_overlap >= 0.5 * min(a[3] - a[1], b[3] - b[1])
                    and h_overlap <= 0.25 * min(a[2] - a[0], b[2] - b[0])):
                out[k], out[k + 1] = out[k + 1], out[k]
                swapped = True
        if not swapped:
            break
    return out


def _reading_order_by_columns(
    regions: list[LayoutRegion],
    page_w: float,
    page_h: float,
    gutter_x: Optional[float] = None,
    all_words: Optional[list[dict[str, Any]]] = None,
) -> list[LayoutRegion]:
    """Sort regions into natural reading order.

    Single column (no `gutter_x`): simple top-to-bottom, ties broken
    left-to-right.

    Two column (`gutter_x` known): cut the page into horizontal bands at
    each wide (gutter-crossing) region's y-extent; within each band emit
    wide regions first (top-to-bottom), then the entire left column
    top-to-bottom, then the entire right column top-to-bottom. This
    yields the natural "left col top-to-bottom, then right col" flow,
    while still interleaving full-width headings, tables, and figures
    at their correct vertical position.

    Region column-membership (left / right / wide) is derived from the
    sides of the *lines* that fall inside each region's bbox -- not from
    the region's bbox geometry alone. ``_resolve_line_sides`` already
    paints every segment of a cross-gutter raw line as ``"wide"``, so
    members of a horizontal row (e.g. the three author cells at the top
    of a paper) inherit ``"wide"`` and get emitted together as part of
    the same band cut, in their natural left-to-right order. TEXT and
    LIST regions use this line-side aggregation; tables, images, and any
    region we cannot align to lines fall back to bbox-based
    classification via ``_region_column_side``.
    """
    if not regions:
        return []

    if gutter_x is None:
        return sorted(regions, key=lambda r: (r.bbox[1], r.bbox[0]))

    gx = gutter_x

    line_meta = _build_line_side_meta(all_words, gx)

    side_cache: Dict[int, str] = {
        id(r): _region_side(r, gx, page_w, line_meta) for r in regions
    }

    def is_wide(r):
        if side_cache[id(r)] == "wide":
            return True
        # Header/footer fallback: a region positioned in the very top or
        # very bottom of the page that genuinely spans both columns
        # (its bbox crosses the gutter) is treated as wide even when
        # the line-side machinery did not flag it. Gutter-crossing is
        # required because a normal column-body block is already ~half
        # the page wide on a typical 2-column layout, so width alone
        # cannot distinguish a real page-spanning footer from an
        # ordinary column block that happens to sit in the top/bottom
        # 8% band.
        x0, _, x1, _ = r.bbox
        width = x1 - x0
        cy = (r.bbox[1] + r.bbox[3]) / 2.0
        in_edge_band = cy < 0.08 * page_h or cy > 0.92 * page_h
        crosses_gutter = x0 < gx < x1
        if in_edge_band and crosses_gutter and width > 0.30 * page_w:
            return True
        return False

    def col_of(r):
        # is_wide() callers have already filtered out wide regions, so
        # the cache value here is "left" or "right" (or, in the defensive
        # bbox-fallback path for regions with no aligned lines, falls
        # back to bbox-centroid against the gutter).
        s = side_cache[id(r)]
        if s == "left":
            return 0
        if s == "right":
            return 1
        cx = (r.bbox[0] + r.bbox[2]) / 2.0
        return 0 if cx < gx else 1

    narrow = [r for r in regions if not is_wide(r)]
    left = [r for r in narrow if col_of(r) == 0]
    right = [r for r in narrow if col_of(r) == 1]
    multi_col = len(left) >= 1 and len(right) >= 1

    if not multi_col:
        return sorted(regions, key=lambda r: (r.bbox[1], r.bbox[0]))

    wide = [r for r in regions if is_wide(r)]
    cuts = sorted(
        {0.0, page_h, *(r.bbox[1] for r in wide), *(r.bbox[3] for r in wide)}
    )

    placed: List[LayoutRegion] = []
    for i in range(len(cuts) - 1):
        y0, y1 = cuts[i], cuts[i + 1]
        if y1 - y0 < 1.0:
            continue
        band = [
            r for r in regions
            if y0 <= ((r.bbox[1] + r.bbox[3]) / 2.0) < y1
        ]
        if not band:
            continue
        band_wide = sorted(
            [r for r in band if is_wide(r)],
            key=lambda r: (r.bbox[1], r.bbox[0]),
        )
        band_narrow = [r for r in band if not is_wide(r)]
        band_left = sorted(
            [r for r in band_narrow if col_of(r) == 0],
            key=lambda r: (r.bbox[1], r.bbox[0]),
        )
        band_right = sorted(
            [r for r in band_narrow if col_of(r) == 1],
            key=lambda r: (r.bbox[1], r.bbox[0]),
        )
        placed.extend(band_wide + band_left + band_right)

    placed_ids = {id(r) for r in placed}
    for r in regions:
        if id(r) not in placed_ids:
            placed.append(r)
    return placed


# --------------------------------------------------------------------------- #
# Small-text-region merging
# --------------------------------------------------------------------------- #

def _word_count(text: str) -> int:
    return len((text or "").split())


def _bbox_edge_distance(a, b) -> float:
    """Edge-to-edge distance between two bboxes; 0 if they touch/overlap."""
    hgap, vgap = _bbox_gap(a, b)
    return float(np.hypot(hgap, vgap))


def _merge_small_text_regions(
    regions: List[LayoutRegion],
    max_small_words: int = _SMALL_TEXT_WORD_THRESHOLD,
    max_gap: Optional[float] = _SMALL_TEXT_MAX_MERGE_GAP,
) -> List[LayoutRegion]:
    """Absorb small TEXT regions into a closer adjacent TEXT neighbor.

    ``regions`` must already be in reading order. A TEXT region is
    "small" when its word count is below ``max_small_words``. For each
    small TEXT region, the closer of its two nearest TEXT neighbors
    (previous and next in reading order, by bbox edge-to-edge distance)
    absorbs it -- *provided* that distance is at most ``max_gap`` PDF
    points. If the only available TEXT neighbors are all farther than
    ``max_gap``, the small region is left alone. Pass ``max_gap=None``
    to disable the cap. Non-TEXT regions act as opaque boundaries -- a
    small TEXT cannot merge across a table, list, or image.

    Text is concatenated in reading order, the bbox is set to the
    union of the two, and typography is carried from the larger
    contributor.

    The pass is iterative on the running result: after a merge, the
    merged region is re-examined and may itself merge again if it is
    still small. This is the "use updated regions for deciding the next
    merge" behaviour.
    """
    if not regions:
        return list(regions)

    out = list(regions)
    i = 0
    while i < len(out):
        r = out[i]
        # A heading split off its paragraph stays apart: neither absorbed nor absorbing.
        if r.type != LayoutRegionType.TEXT or r.heading:
            i += 1
            continue
        if _word_count(r.text) >= max_small_words:
            i += 1
            continue

        # Nearest TEXT neighbor on each side in reading order.
        prev_idx: Optional[int] = None
        for j in range(i - 1, -1, -1):
            if out[j].type == LayoutRegionType.TEXT:
                prev_idx = None if out[j].heading else j
                break
        next_idx: Optional[int] = None
        for j in range(i + 1, len(out)):
            if out[j].type == LayoutRegionType.TEXT:
                next_idx = None if out[j].heading else j
                break

        if prev_idx is None and next_idx is None:
            i += 1
            continue

        candidates: List[Tuple[int, float]] = []
        if prev_idx is not None:
            candidates.append(
                (prev_idx, _bbox_edge_distance(r.bbox, out[prev_idx].bbox))
            )
        if next_idx is not None:
            candidates.append(
                (next_idx, _bbox_edge_distance(r.bbox, out[next_idx].bbox))
            )
        if max_gap is not None:
            candidates = [c for c in candidates if c[1] <= max_gap]
        if not candidates:
            i += 1
            continue
        target_idx = min(candidates, key=lambda t: t[1])[0]
        target = out[target_idx]

        # Reading-order-preserving concatenation: earlier region first.
        if target_idx < i:
            merged_text = (target.text + " " + r.text).strip()
        else:
            merged_text = (r.text + " " + target.text).strip()
        merged_bbox = (
            min(target.bbox[0], r.bbox[0]),
            min(target.bbox[1], r.bbox[1]),
            max(target.bbox[2], r.bbox[2]),
            max(target.bbox[3], r.bbox[3]),
        )
        # Carry the larger contributor's typography forward.
        larger = (
            target if _word_count(target.text) >= _word_count(r.text) else r
        )
        out[target_idx] = LayoutRegion(
            type=LayoutRegionType.TEXT,
            bbox=merged_bbox,
            text=merged_text,
            font_size=larger.font_size,
            is_bold=larger.is_bold,
        )

        # Remove the absorbed region and re-examine the merged result,
        # which may itself still be small.
        out.pop(i)
        if target_idx < i:
            i = target_idx
        else:
            # ``target`` shifted left by one after the pop.
            i = target_idx - 1

    return out


# --------------------------------------------------------------------------- #
# Rasterization
# --------------------------------------------------------------------------- #

def _render_all_pages(pdf_path: str, dpi: int) -> Dict[int, Tuple[np.ndarray, float]]:
    from app.modules.parsers.pdf.pdf_rasterizer import render_all_pages_from_path_sync

    return render_all_pages_from_path_sync(pdf_path, dpi)


def _render_page_batch(
    pdf_path: str, page_numbers: list[int], dpi: int
) -> dict[int, tuple[np.ndarray, float]]:
    from app.modules.parsers.pdf.pdf_rasterizer import render_batch_from_path_sync

    return render_batch_from_path_sync(pdf_path, page_numbers, dpi)


def _rasterize_page(
    page,
    dpi: int,
    pdf_path: Optional[str] = None,
    raster_cache: Optional[DocumentRasterCache] = None,
) -> Tuple[np.ndarray, float]:
    from app.modules.parsers.pdf.pdf_rasterizer import (
        render_page_from_bytes_sync,
        render_page_from_path_sync,
    )

    page_number = int(getattr(page, "page_number", 1))
    if raster_cache is not None:
        return raster_cache.get(page_number)
    if pdf_path:
        return render_page_from_path_sync(pdf_path, page_number, dpi)
    stream = page.pdf.stream
    stream.seek(0)
    return render_page_from_bytes_sync(stream.read(), page_number, dpi)


def _binarize_foreground(img_rgb: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(img_rgb, cv2.COLOR_RGB2GRAY)
    bw = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
        cv2.THRESH_BINARY_INV, 35, 12,
    )
    return bw


# --------------------------------------------------------------------------- #
# Geometry / helpers
# --------------------------------------------------------------------------- #

def _valid_bbox(b) -> bool:
    if b is None or len(b) != 4:
        return False
    x0, y0, x1, y1 = b
    return x1 > x0 and y1 > y0


def _inflate_if_thin(b, eps=0.5):
    x0, y0, x1, y1 = b
    if x1 - x0 < 1.0:
        x0 -= eps; x1 += eps
    if y1 - y0 < 1.0:
        y0 -= eps; y1 += eps
    return (x0, y0, x1, y1)


def _clamp_bbox(b, page_w: float, page_h: float):
    x0, y0, x1, y1 = b
    return (
        max(0.0, min(x0, page_w)),
        max(0.0, min(y0, page_h)),
        max(0.0, min(x1, page_w)),
        max(0.0, min(y1, page_h)),
    )


def _iou(a, b) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix0 = max(ax0, bx0); iy0 = max(ay0, by0)
    ix1 = min(ax1, bx1); iy1 = min(ay1, by1)
    iw = max(0.0, ix1 - ix0); ih = max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    a_area = max(0.0, ax1 - ax0) * max(0.0, ay1 - ay0)
    b_area = max(0.0, bx1 - bx0) * max(0.0, by1 - by0)
    union = a_area + b_area - inter
    return inter / union if union > 0 else 0.0


def _bbox_gap(a, b) -> Tuple[float, float]:
    hgap = max(a[0] - b[2], b[0] - a[2], 0.0)
    vgap = max(a[1] - b[3], b[1] - a[3], 0.0)
    return hgap, vgap


def _x_projections_overlap(a, b) -> bool:
    return a[0] < b[2] and b[0] < a[2]


def _y_projections_overlap(a, b) -> bool:
    return a[1] < b[3] and b[1] < a[3]


def _overlap_ratio(box: Tuple[float, float, float, float],
                   ref: Tuple[float, float, float, float]) -> float:
    bx0, by0, bx1, by1 = box
    rx0, ry0, rx1, ry1 = ref
    ix0 = max(bx0, rx0); iy0 = max(by0, ry0)
    ix1 = min(bx1, rx1); iy1 = min(by1, ry1)
    iw = max(0.0, ix1 - ix0); ih = max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    box_area = max(0.0, bx1 - bx0) * max(0.0, by1 - by0)
    if box_area <= 0:
        return 0.0
    return inter / box_area


def _word_center_in_bbox(item, bbox) -> bool:
    try:
        x0 = float(item["x0"]); x1 = float(item["x1"])
        y0 = float(item["top"]); y1 = float(item["bottom"])
    except (KeyError, ValueError, TypeError):
        return False
    cx = (x0 + x1) / 2.0
    cy = (y0 + y1) / 2.0
    return bbox[0] <= cx <= bbox[2] and bbox[1] <= cy <= bbox[3]


def _tight_bbox_from_words(words, pad: float = 0.0):
    if not words:
        return None
    try:
        x0 = min(float(w["x0"]) for w in words)
        x1 = max(float(w["x1"]) for w in words)
        y0 = min(float(w["top"]) for w in words)
        y1 = max(float(w["bottom"]) for w in words)
    except (KeyError, ValueError, TypeError):
        return None
    return (x0 - pad, y0 - pad, x1 + pad, y1 + pad)


def _ink_density(img_rgb: np.ndarray, bbox, scale: float) -> float:
    if img_rgb is None:
        return 0.0
    H, W = img_rgb.shape[:2]
    x0 = max(0, int(round(bbox[0] * scale)))
    y0 = max(0, int(round(bbox[1] * scale)))
    x1 = min(W, int(round(bbox[2] * scale)))
    y1 = min(H, int(round(bbox[3] * scale)))
    if x1 - x0 < 2 or y1 - y0 < 2:
        return 0.0
    crop = img_rgb[y0:y1, x0:x1]
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    return float((gray < 245).mean())


def _crop_image(
    img_rgb: np.ndarray, bbox: tuple[float, float, float, float], scale: float,
) -> tuple[Optional[bytes], str]:
    """The region's pixels as (bytes, "png" | "jpeg"), whichever encodes smaller.

    Photos as PNG run to megabytes each, and a record's blocks (images inline)
    must fit the storage service's 30 MB per-file limit; charts and line art stay
    lossless because PNG wins for them.
    """
    if img_rgb is None:
        return None, "png"
    H, W = img_rgb.shape[:2]
    x0 = max(0, int(round(bbox[0] * scale)))
    y0 = max(0, int(round(bbox[1] * scale)))
    x1 = min(W, int(round(bbox[2] * scale)))
    y1 = min(H, int(round(bbox[3] * scale)))
    if x1 - x0 < 1 or y1 - y0 < 1:
        return None, "png"
    crop = Image.fromarray(img_rgb[y0:y1, x0:x1])
    png, jpeg = io.BytesIO(), io.BytesIO()
    crop.save(png, format="PNG")
    crop.convert("RGB").save(jpeg, format="JPEG", quality=_JPEG_QUALITY)
    if jpeg.tell() < png.tell():
        return jpeg.getvalue(), "jpeg"
    return png.getvalue(), "png"


_JPEG_QUALITY = 85


def _safe_text_in_bbox(page, bbox) -> str:
    try:
        return (
            page.within_bbox(bbox).extract_text(x_tolerance_ratio=0.15) or ""
        ).strip()
    except Exception:
        return ""


def _hyperlink_bbox(link: Dict[str, Any]) -> Optional[Tuple[float, float, float, float]]:
    try:
        return (
            float(link["x0"]),
            float(link["top"]),
            float(link["x1"]),
            float(link["bottom"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _hyperlink_uri(link: Dict[str, Any]) -> str:
    uri = link.get("uri")
    if uri is None:
        return ""
    if isinstance(uri, bytes):
        return uri.decode("utf-8", errors="replace").strip()
    return str(uri).strip()


def _page_hyperlinks(page) -> List[Dict[str, Any]]:
    try:
        return list(page.hyperlinks or [])
    except Exception:
        return []


def _hyperlink_anchor_for_region(
    link: Dict[str, Any],
    region_words: List[Dict[str, Any]],
) -> Optional[Tuple[str, str]]:
    uri = _hyperlink_uri(link)
    if not uri:
        return None
    link_bbox = _hyperlink_bbox(link)
    if link_bbox is None:
        return None
    link_words = [w for w in region_words if _word_center_in_bbox(w, link_bbox)]
    if not link_words:
        return None
    link_words.sort(key=lambda w: (float(w["top"]), float(w["x0"])))
    anchor = " ".join(str(w.get("text", "")) for w in link_words).strip()
    if not anchor:
        return None
    return anchor, uri


def _append_hyperlink_url_to_text(text: str, anchor: str, uri: str) -> str:
    if not text or not anchor or not uri:
        return text
    marker = f"{anchor} ({uri})"
    if marker in text:
        return text
    pos = text.find(anchor)
    if pos < 0:
        return text
    return text[: pos + len(anchor)] + f" ({uri})" + text[pos + len(anchor) :]


def _inject_hyperlinks_into_text(
    text: str,
    hyperlinks: List[Dict[str, Any]],
    region_words: List[Dict[str, Any]],
) -> str:
    if not text or not hyperlinks or not region_words:
        return text
    spans: List[Tuple[str, str]] = []
    for link in hyperlinks:
        pair = _hyperlink_anchor_for_region(link, region_words)
        if pair is not None:
            spans.append(pair)
    if not spans:
        return text
    for anchor, uri in sorted(spans, key=lambda x: len(x[0]), reverse=True):
        text = _append_hyperlink_url_to_text(text, anchor, uri)
    return text


def _inject_hyperlinks_into_region(
    region: LayoutRegion,
    hyperlinks: List[Dict[str, Any]],
    all_words: List[Dict[str, Any]],
) -> None:
    if not hyperlinks or region.type == LayoutRegionType.IMAGE:
        return
    region_words = [w for w in all_words if _word_center_in_bbox(w, region.bbox)]
    if not region_words:
        return

    original = region.text
    if region.text:
        region.text = _inject_hyperlinks_into_text(
            region.text, hyperlinks, region_words,
        )

    if region.list_items:
        region.list_items = [
            _inject_hyperlinks_into_text(item, hyperlinks, region_words)
            for item in region.list_items
        ]

    if region.table_grid:
        before = _grid_to_text(region.table_grid)
        region.table_grid = [
            [
                # a model grid's None marks a slot a spanning cell covers: it stays None
                None if cell is None and region.from_model_grid else _inject_hyperlinks_into_text(
                    str(cell or ""), hyperlinks, region_words,
                )
                for cell in row
            ]
            for row in region.table_grid
        ]
        # A table merged with a neighbour keeps that neighbour's text beside its grid.
        head, found, tail = (original or "").partition(before) if before else ("", "", "")
        region.text = (
            _inject_hyperlinks_into_text(head, hyperlinks, region_words)
            + _grid_to_text(region.table_grid)
            + _inject_hyperlinks_into_text(tail, hyperlinks, region_words)
        ) if found else _grid_to_text(region.table_grid)


def _inject_hyperlinks_into_regions(
    regions: List[LayoutRegion],
    page,
    all_words: List[Dict[str, Any]],
) -> List[LayoutRegion]:
    hyperlinks = _page_hyperlinks(page)
    if not hyperlinks:
        return regions
    for region in regions:
        _inject_hyperlinks_into_region(region, hyperlinks, all_words)
    return regions


def _grid_to_text(grid) -> str:
    rows = []
    for row in (grid or []):
        cells = [(c or "").strip() for c in row]
        rows.append(" | ".join(cells))
    return "\n".join(rows).strip()

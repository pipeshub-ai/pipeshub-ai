"""Gate settings for the pdfplumber layout model (app.modules.parsers.pdf.table_detector)."""
import importlib
import os
from collections.abc import Callable, Iterator
from types import ModuleType

import numpy as np
import pytest

from app.modules.parsers.pdf import table_detector as td
from tests.support.fresh_module import fresh_copy


@pytest.fixture
def fresh_td(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], ModuleType]]:
    """The module re-imported under the test's env, with no cached sessions."""
    def load() -> ModuleType:
        mod = importlib.reload(td)
        mod._sessions.clear()
        return mod
    yield load
    monkeypatch.undo()
    importlib.reload(td)


def test_bundled_gate_model_ships_with_the_code() -> None:
    assert td._GATE_MODEL_BUNDLED.is_file()
    assert td._GATE_MODEL_BUNDLED.stat().st_size > 1_000_000


def test_gate_thresholds_come_from_env(monkeypatch: pytest.MonkeyPatch, fresh_td: Callable[[], ModuleType]) -> None:
    monkeypatch.setenv("PDF_TABLE_GATE_TABLE_SCORE", "0.35")
    monkeypatch.setenv("PDF_TABLE_GATE_PICTURE_SCORE", "0.6")
    monkeypatch.setenv("PDF_TABLE_GATE_PICTURE_AREA", "0.02")
    mod = fresh_td()
    assert (mod._GATE_MIN_SCORE, mod._GATE_PICTURE_MIN_SCORE, mod._GATE_PICTURE_MIN_AREA) == (0.35, 0.6, 0.02)


def test_gate_defaults(monkeypatch: pytest.MonkeyPatch, fresh_td: Callable[[], ModuleType]) -> None:
    monkeypatch.delenv("PDF_TABLE_GATE_TABLE_SCORE", raising=False)
    monkeypatch.delenv("PDF_TABLE_GATE_PICTURE_SCORE", raising=False)
    monkeypatch.delenv("PDF_TABLE_GATE_PICTURE_AREA", raising=False)
    mod = fresh_td()
    assert (mod._GATE_MIN_SCORE, mod._GATE_PICTURE_MIN_SCORE, mod._GATE_PICTURE_MIN_AREA) == (0.2, 0.3, 0.005)


def test_gate_loads_the_bundled_model_unless_turned_off(monkeypatch: pytest.MonkeyPatch, fresh_td: Callable[[], ModuleType]) -> None:
    pytest.importorskip("onnxruntime")
    monkeypatch.delenv("PDF_TABLE_GATE_MODEL", raising=False)
    mod = fresh_td()
    assert mod._session("gate") is not None

    monkeypatch.setenv("PDF_TABLE_GATE_MODEL", "off")
    mod = fresh_td()
    assert mod._session("gate") is None


def test_model_threads_do_not_spin_between_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("onnxruntime")
    monkeypatch.delenv("PDF_TABLE_GATE_MODEL", raising=False)
    opts = fresh_copy(td)._session("gate").get_session_options()
    assert opts.get_session_config_entry("session.intra_op.allow_spinning") == "0"


@pytest.mark.parametrize(
    ("explicit", "lane", "expected"),
    [(None, None, 4), (None, "1", 1), (None, "3", 3), (None, "0", 4), (None, "x", 4),
     ("2", "1", 2), ("0", "1", 0), ("6", None, 6)],
)
def test_threads_from_lane_env(
    monkeypatch: pytest.MonkeyPatch, fresh_td: Callable[[], ModuleType], explicit: str | None, lane: str | None, expected: int
) -> None:
    monkeypatch.delenv("PDF_TABLE_MODEL_THREADS", raising=False)
    monkeypatch.delenv("PIPESHUB_LANE_THREADS", raising=False)
    if explicit is not None:
        monkeypatch.setenv("PDF_TABLE_MODEL_THREADS", explicit)
    if lane is not None:
        monkeypatch.setenv("PIPESHUB_LANE_THREADS", lane)
    assert fresh_td()._threads() == expected


def test_explicit_threads_win(monkeypatch: pytest.MonkeyPatch, fresh_td: Callable[[], ModuleType]) -> None:
    """A setting made when the module was imported beats a lane value that arrives later."""
    monkeypatch.setenv("PDF_TABLE_MODEL_THREADS", "0")
    mod = fresh_td()
    monkeypatch.setenv("PIPESHUB_LANE_THREADS", "1")
    assert mod._threads() == 0


@pytest.mark.parametrize("raw", [None, "2", "0", "", "junk"])
def test_legacy_thread_constant_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, fresh_td: Callable[[], ModuleType], raw: str | None
) -> None:
    monkeypatch.delenv("PIPESHUB_LANE_THREADS", raising=False)
    if raw is None:
        monkeypatch.delenv("PDF_TABLE_MODEL_THREADS", raising=False)
    else:
        monkeypatch.setenv("PDF_TABLE_MODEL_THREADS", raw)
    try:
        legacy = int(os.environ.get("PDF_TABLE_MODEL_THREADS", "4"))
    except ValueError:
        with pytest.raises(ValueError):
            fresh_td()
        return
    mod = fresh_td()
    assert mod._THREADS == legacy and mod._threads() == legacy


class _FakeHeron:
    """Boxes each page's table at a page-specific x0, so results can be traced to their page."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def run(self, _outputs: object, feeds: dict) -> tuple:
        self.calls.append(feeds)
        n = len(feeds["images"])
        w, h = feeds["orig_target_sizes"][:, :1], feeds["orig_target_sizes"][:, 1:]
        x0 = feeds["images"][:, 0, 0, :1].astype(np.float32) / 100 * w
        boxes = np.concatenate([x0, 0 * h, w, h], axis=1)[:, None, :]
        return np.full((n, 1), td._HERON_TABLE_LABEL), boxes, np.full((n, 1), 0.9)


def _page_img(marker: int) -> np.ndarray:
    return np.full((792, 612, 3), marker, np.uint8)


def test_batch_runs_heron_once_for_the_pages_the_gate_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    heron = _FakeHeron()
    monkeypatch.setenv("PDF_TABLE_MODEL", "heron")
    monkeypatch.setitem(td._sessions, "heron", heron)
    monkeypatch.setitem(td._sessions, "gate", object())
    monkeypatch.setattr(td, "_gate", lambda _gate, img: (int(img[0, 0, 0]) != 30, []))

    out = td.detect_layout_boxes_batch([_page_img(10), _page_img(30), _page_img(50)])

    assert len(heron.calls) == 1 and heron.calls[0]["images"].shape == (2, 3, td._HERON_SIZE, td._HERON_SIZE)
    assert heron.calls[0]["orig_target_sizes"].tolist() == [[612, 792], [612, 792]]
    assert [round(o["table"][0][0][0], 2) if o["table"] else None for o in out] == [0.1, None, 0.5]
    assert out[1] == {"table": [], "picture": [], "caption": [], "gate_only": True}
    assert "gate_only" not in out[0]
    assert out[0]["table"] is not out[2]["table"]


def test_batch_skips_heron_when_the_gate_passes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    heron = _FakeHeron()
    monkeypatch.setenv("PDF_TABLE_MODEL", "heron")
    monkeypatch.setitem(td._sessions, "heron", heron)
    monkeypatch.setitem(td._sessions, "gate", object())
    monkeypatch.setattr(td, "_gate", lambda _gate, _img: (False, []))

    assert td.detect_layout_boxes_batch([_page_img(1), _page_img(2)]) == [{"table": [], "picture": [], "caption": [], "gate_only": True}] * 2
    assert heron.calls == []


def test_batch_without_a_model_or_on_failure_is_none_per_page(monkeypatch: pytest.MonkeyPatch) -> None:
    assert td.detect_layout_boxes_batch([_page_img(1), _page_img(2)]) == [None, None]  # PDF_TABLE_MODEL=off

    class Broken:
        def run(self, *_args: object) -> None:
            raise RuntimeError("bad input")

    monkeypatch.setenv("PDF_TABLE_MODEL", "heron")
    monkeypatch.setitem(td._sessions, "heron", Broken())
    monkeypatch.setitem(td._sessions, "gate", None)
    assert td.detect_layout_boxes_batch([_page_img(1), _page_img(2)]) == [None, None]


def test_a_heron_failure_keeps_the_gate_results_of_skipped_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken:
        def run(self, *_args: object) -> None:
            raise RuntimeError("bad input")

    icon = [((0.1, 0.1, 0.12, 0.12), 0.8)]
    monkeypatch.setenv("PDF_TABLE_MODEL", "heron")
    monkeypatch.setitem(td._sessions, "heron", Broken())
    monkeypatch.setitem(td._sessions, "gate", object())
    monkeypatch.setattr(td, "_gate", lambda _gate, img: (False, icon) if int(img[0, 0, 0]) == 1 else (True, []))

    out = td.detect_layout_boxes_batch([_page_img(1), _page_img(2)])

    assert out == [{"table": [], "picture": icon, "caption": [], "gate_only": True}, None]


def test_a_gate_failure_on_one_page_leaves_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    def gate(_sess: object, img: np.ndarray) -> tuple:
        if int(img[0, 0, 0]) == 2:
            raise RuntimeError("bad page")
        return False, []

    monkeypatch.setenv("PDF_TABLE_MODEL", "heron")
    monkeypatch.setitem(td._sessions, "heron", _FakeHeron())
    monkeypatch.setitem(td._sessions, "gate", object())
    monkeypatch.setattr(td, "_gate", gate)

    out = td.detect_layout_boxes_batch([_page_img(1), _page_img(2)])

    assert out == [{"table": [], "picture": [], "caption": [], "gate_only": True}, None]


def test_single_page_detection_is_a_batch_of_one(monkeypatch: pytest.MonkeyPatch) -> None:
    heron = _FakeHeron()
    monkeypatch.setenv("PDF_TABLE_MODEL", "heron")
    monkeypatch.setitem(td._sessions, "heron", heron)
    monkeypatch.setitem(td._sessions, "gate", None)

    out = td.detect_layout_boxes(_page_img(20))

    assert len(heron.calls) == 1 and out["table"][0][0][0] == pytest.approx(0.2) and out["picture"] == []


class _FakeGate:
    def __init__(self, rows: list[list[float]]) -> None:
        self.rows = np.array(rows, np.float32).reshape(-1, 6)

    def run(self, _outputs: object, _feeds: dict) -> list[np.ndarray]:
        return [self.rows]


@pytest.mark.parametrize(
    ("rows", "passes"),
    [
        ([], False),
        ([[td._GATE_TABLE_LABEL, 0.25, 64, 700, 90, 725]], True),  # a table of any size
        ([[1, 0.9, 64, 700, 90, 725]], False),  # an admonition icon: 0.13% of the page
        ([[18, 0.9, 64, 700, 90, 725], [1, 0.4, 64, 200, 90, 225]], False),
        ([[18, 0.31, 100, 100, 400, 300]], True),  # a chart
        ([[1, 0.29, 100, 100, 400, 300]], False),  # below the picture score
        ([[1, 0.9, 0, 0, 60, 42]], True),  # just over 0.5% of the page
        ([[1, 0.9, 0, 0, 60, 41]], False),  # just under it
    ],
)
def test_gate_needs_a_table_or_a_picture_big_enough_to_matter(rows: list[list[float]], passes: bool) -> None:
    assert td._gate(_FakeGate(rows), np.zeros((842, 596, 3), np.uint8))[0] is passes


def test_a_skipped_page_keeps_the_gates_small_pictures(monkeypatch: pytest.MonkeyPatch) -> None:
    """Heron boxes admonition icons as pictures; without them the note beside an icon can read as a table."""
    icon = [1, 0.4, 59.6, 84.2, 89.4, 109.46]
    faint = [1, 0.2, 100, 100, 130, 130]
    passes, small = td._gate(_FakeGate([icon, faint]), np.zeros((842, 596, 3), np.uint8))
    assert not passes and small == [(pytest.approx((0.1, 0.1, 0.15, 0.13)), pytest.approx(0.4))]

    heron = _FakeHeron()
    monkeypatch.setenv("PDF_TABLE_MODEL", "heron")
    monkeypatch.setitem(td._sessions, "heron", heron)
    monkeypatch.setitem(td._sessions, "gate", _FakeGate([icon]))
    out = td.detect_layout_boxes(np.zeros((842, 596, 3), np.uint8))
    assert heron.calls == [] and out["table"] == [] and len(out["picture"]) == 1

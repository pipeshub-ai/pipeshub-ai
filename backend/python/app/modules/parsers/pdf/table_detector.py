"""Learned table and picture boxes for the pdfplumber PDF path.

Docling's heron layout model (RT-DETR, Apache-2.0, ONNX export) proposes table
and picture boxes; the caller fills table cells from the PDF text layer. A small
PP-DocLayout-S model (bundled in models/) gates it so heron only runs on pages
that may hold a table or a picture. Any failure to load or run a model disables
detection, leaving the rule-based finders alone.
"""

import logging
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import cv2
import numpy as np

from app.utils.error_class import error_text, log_failure

if TYPE_CHECKING:
    from onnxruntime import InferenceSession

logger = logging.getLogger(__name__)

_HERON_REPO = "docling-project/docling-layout-heron-onnx"
# The label ids below belong to this export; the Dockerfile downloads the same revision.
_HERON_REVISION = "40bde044036bb181c130ddf6c51792187268748f"
_HERON_SIZE = 640
_HERON_TABLE_LABEL = 8
_HERON_PICTURE_LABEL = 6
_HERON_CAPTION_LABEL = 0
_TABLE_MIN_SCORE = 0.5
_PICTURE_MIN_SCORE = 0.5

# PP-DocLayout-S ONNX: the bundled file unless PDF_TABLE_GATE_MODEL names another;
# "off" sends every page to heron.
_GATE_MODEL_ENV = "PDF_TABLE_GATE_MODEL"
_GATE_MODEL_BUNDLED = Path(__file__).with_name("models") / "pp_doclayout_s.onnx"
_GATE_SIZE = 480
_GATE_TABLE_LABEL = 8
_GATE_PICTURE_LABELS = (1, 18)  # image, chart
# A page goes to heron when the gate scores a table, or an image or chart, at or
# above these. Lower sends more pages (slower, a little more recall).
_GATE_MIN_SCORE = float(os.environ.get("PDF_TABLE_GATE_TABLE_SCORE", "0.2"))
_GATE_PICTURE_MIN_SCORE = float(os.environ.get("PDF_TABLE_GATE_PICTURE_SCORE", "0.3"))
# An image or chart smaller than this fraction of the page (an admonition icon,
# a bullet glyph, a logo) doesn't send the page to heron on its own: on manuals
# such icons sent a third of all pages to heron for no table and no figure.
_GATE_PICTURE_MIN_AREA = float(os.environ.get("PDF_TABLE_GATE_PICTURE_AREA", "0.005"))
_GATE_MEAN = np.array([0.485, 0.456, 0.406], np.float32)
_GATE_STD = np.array([0.229, 0.224, 0.225], np.float32)

# Docling runs this model with 4 threads too (LayoutPredictor's default).
_THREADS = int(os.environ.get("PDF_TABLE_MODEL_THREADS", "4"))
_THREADS_EXPLICIT = "PDF_TABLE_MODEL_THREADS" in os.environ


def _threads() -> int:
    """ONNX intra-op threads: an explicit setting (0 included) wins, then the
    value a parse-pool lane hands its worker, then the default."""
    if _THREADS_EXPLICIT:
        return _THREADS
    lane = os.environ.get("PIPESHUB_LANE_THREADS", "")
    return int(lane) if lane.isdigit() and int(lane) > 0 else _THREADS


_lock = threading.Lock()
_sessions: dict = {}


def _session(name: str) -> Optional["InferenceSession"]:
    """Load once per process; None (and a single warning) if it can't load."""
    with _lock:
        if name not in _sessions:
            try:
                import onnxruntime as ort

                if name == "heron":
                    from huggingface_hub import hf_hub_download

                    path = hf_hub_download(_HERON_REPO, "model.onnx", revision=_HERON_REVISION)
                else:
                    path = os.environ.get(_GATE_MODEL_ENV) or str(_GATE_MODEL_BUNDLED)
                    if path == "off":
                        path = None
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = _threads()
                opts.inter_op_num_threads = 1
                # Idle threads otherwise busy-wait after each run, taking CPU from the
                # page work between model calls and from the other parse lanes.
                opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
                _sessions[name] = ort.InferenceSession(
                    path, opts, providers=["CPUExecutionProvider"]
                ) if path else None
            except Exception as e:
                logger.warning("Table model %s unavailable, using rule-based tables only: %s", name, error_text(e))
                _sessions[name] = None
        return _sessions[name]


def _gate(
    sess: "InferenceSession", img_rgb: np.ndarray,
) -> tuple[bool, list[tuple[tuple[float, float, float, float], float]]]:
    """(whether the page goes to heron, the pictures too small to send it there).

    On a page heron skips, the small pictures (admonition icons) stand in for the
    boxes heron would have drawn round them: an icon region keeps the aligned-table
    finder from reading the note beside it as a table."""
    h, w = img_rgb.shape[:2]
    x = cv2.resize(img_rgb, (_GATE_SIZE, _GATE_SIZE), interpolation=cv2.INTER_CUBIC)
    x = ((x.astype(np.float32) / 255.0 - _GATE_MEAN) / _GATE_STD).transpose(2, 0, 1)[None]
    out = sess.run(None, {
        "image": x,
        "scale_factor": np.array([[_GATE_SIZE / h, _GATE_SIZE / w]], np.float32),
    })[0]
    min_area = _GATE_PICTURE_MIN_AREA * w * h
    small = []
    for c, s, x0, y0, x1, y1 in out:
        if int(c) == _GATE_TABLE_LABEL and s >= _GATE_MIN_SCORE:
            return True, []
        if int(c) in _GATE_PICTURE_LABELS and s >= _GATE_PICTURE_MIN_SCORE:
            if (x1 - x0) * (y1 - y0) >= min_area:
                return True, []
            small.append(((float(x0) / w, float(y0) / h, float(x1) / w, float(y1) / h), float(s)))
    return False, small


def detect_layout_boxes(
    img_rgb: np.ndarray,
) -> Optional[dict[str, list[tuple[tuple[float, float, float, float], float]]]]:
    """{"table": [...], "picture": [...], "caption": [...]}: boxes as fractions of the image
    (x0, y0, x1, y1) with scores, or None when no model is available. Fractions,
    because a raster's nominal scale can disagree with pdfplumber's page size
    (e.g. pages with a non-default UserUnit)."""
    return detect_layout_boxes_batch([img_rgb])[0]


def detect_layout_boxes_batch(
    imgs_rgb: list[np.ndarray],
) -> list[Optional[dict[str, list[tuple[tuple[float, float, float, float], float]]]]]:
    """``detect_layout_boxes`` of each image, with one heron call for all the pages
    the gate passes: the same boxes as page by page, for less CPU per page."""
    heron = None if os.environ.get("PDF_TABLE_MODEL", "heron") == "off" else _session("heron")
    if heron is None:
        return [None] * len(imgs_rgb)
    gate = _session("gate")
    out: list[Optional[dict]] = []
    todo: list[int] = []
    for i, img in enumerate(imgs_rgb):
        try:
            go, small = (True, []) if gate is None else _gate(gate, img)
        except Exception as e:
            log_failure(logger, "table_model.page_failed", e, level=logging.WARNING, include_error_text=False)
            out.append(None)
            continue
        # gate_only: the pictures are the gate's small boxes, not heron's.
        out.append({"table": [], "picture": small, "caption": [], "gate_only": True})
        if go:
            todo.append(i)
    if not todo:
        return out
    try:
        sizes = [imgs_rgb[i].shape[1::-1] for i in todo]  # (w, h)
        labels, boxes, scores = heron.run(None, {
            "images": np.ascontiguousarray(np.stack([
                cv2.resize(imgs_rgb[i], (_HERON_SIZE, _HERON_SIZE), interpolation=cv2.INTER_CUBIC).transpose(2, 0, 1)
                for i in todo
            ])),
            "orig_target_sizes": np.array(sizes, np.int64),
        })
    except Exception as e:
        # Only the pages sent to heron fall back; the gate's results for the others stand.
        log_failure(logger, "table_model.batch_failed", e, level=logging.WARNING, include_error_text=False, pages=len(todo))
        for i in todo:
            out[i] = None
        return out

    def pick(k: int, label: int, min_score: float) -> list[tuple[tuple[float, float, float, float], float]]:
        w, h = sizes[k]
        return [
            ((float(b[0]) / w, float(b[1]) / h, float(b[2]) / w, float(b[3]) / h), float(s))
            for lab, b, s in zip(labels[k], boxes[k], scores[k])
            if int(lab) == label and s >= min_score
        ]
    for k, i in enumerate(todo):
        out[i] = {
            "table": pick(k, _HERON_TABLE_LABEL, _TABLE_MIN_SCORE),
            "picture": pick(k, _HERON_PICTURE_LABEL, _PICTURE_MIN_SCORE),
            "caption": pick(k, _HERON_CAPTION_LABEL, _PICTURE_MIN_SCORE),
        }
    return out

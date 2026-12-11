"""The OCR model files PipesHub ships, pinned by sha256, and how they are fetched and checked.

The image fetches them at build time (``python -m app.modules.ocr.models fetch``, as the embedding and layout models
are baked in), so an install never downloads a model at run time. An air-gapped install runs the same command on a
machine with access, copies the folder, and points ``OCR_MODEL_DIR`` at it. A file whose hash does not match is
never loaded: the engine that needs it is reported unavailable and the next engine in the chain reads the page.

RapidOCR's PP-OCRv6 small models ship inside its (hash-locked) wheel, and Tesseract's come from the OS packages, so
neither is fetched here; ``engines`` checks at build time that every engine an image needs is there, including
Tesseract's Hindi model (``tesseract-ocr-hin``), which must match its pinned hash.
"""

from __future__ import annotations

import hashlib
import importlib
import logging
import os
import shutil
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Final

MODEL_DIR_ENV: Final = "OCR_MODEL_DIR"
# The folder's name under the user's cache root when ``OCR_MODEL_DIR`` is not set.
DEFAULT_MODEL_DIR_NAME: Final = "pipeshub-ocr"


@dataclass(frozen=True)
class ModelFile:
    name: str
    url: str
    sha256: str


# OnnxTR's docTR models (Apache-2.0): the text detector and the Latin recognizer (French vocabulary).
ONNXTR_DET: Final = ModelFile(
    "db_mobilenet_v3_large-4987e7bd.onnx",
    "https://github.com/felixdittrich92/OnnxTR/releases/download/v0.2.0/db_mobilenet_v3_large-4987e7bd.onnx",
    "4987e7bdea372559808bd5add85fda10e179dc639696fb489e59a197a25b4c64",
)
ONNXTR_REC: Final = ModelFile(
    "crnn_mobilenet_v3_small-bded4d49.onnx",
    "https://github.com/felixdittrich92/OnnxTR/releases/download/v0.0.1/crnn_mobilenet_v3_small-bded4d49.onnx",
    "bded4d49b3e91dac24591ed4f0af3de4c3baab1f9cc07e8e7dc07c9ba66b3b33",
)
SHIPPED: Final[tuple[ModelFile, ...]] = (ONNXTR_DET, ONNXTR_REC)
# What the chain, the page renderer and the layer writer import. An engine that cannot be imported reads nothing,
# so the build-time check and the real-tools suites treat it as missing.
ENGINE_MODULES: Final[tuple[str, ...]] = ("onnxtr", "onnxruntime", "rapidocr", "ocrmypdf", "pypdfium2")
# RapidOCR's PP-OCRv6 small models, inside its wheel (``rapidocr/models``).
RAPIDOCR_BUNDLED: Final[tuple[str, ...]] = ("PP-OCRv6_det_small.onnx", "PP-OCRv6_rec_small.onnx")
# Tesseract's Hindi model (tessdata_fast 4.1.0, Apache-2.0), which reads the chain's Devanagari lines. It comes from
# the OS package ``tesseract-ocr-hin`` (Debian ships tessdata_fast) and is checked here by hash, never fetched.
TESSERACT_HINDI: Final = ModelFile(
    "hin.traineddata",
    "https://github.com/tesseract-ocr/tessdata_fast/raw/4.1.0/hin.traineddata",
    "4c73ffc59d497c186b19d1e90f5d721d678ea6b2e277b719bee4e2af12271825",
)


class ModelUnavailable(RuntimeError):
    """A pinned model file is missing or does not match its hash."""


def model_dir() -> Path:
    """``OCR_MODEL_DIR`` (the image sets it to the folder it bakes), else ``pipeshub-ocr`` in the user's cache root
    (``XDG_CACHE_HOME``, else ``~/.cache``), where Hugging Face keeps its own models: the prefetch and the app read
    the same folder, and a user who is not root can write it."""
    configured = os.environ.get(MODEL_DIR_ENV)
    if configured:
        return Path(configured)
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / DEFAULT_MODEL_DIR_NAME


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def checked_path(model: ModelFile, directory: Path | None = None) -> Path:
    """The local path of ``model``, after its hash is checked. Raises ``ModelUnavailable``; never downloads."""
    path = (directory or model_dir()) / model.name
    try:
        if not path.is_file():
            raise ModelUnavailable(f"OCR model file {model.name} is not installed")
        matches = _sha256(path) == model.sha256
    except OSError as exc:
        # A folder this service may not read (another user's cache) is a missing model, not a crash.
        raise ModelUnavailable(f"OCR model file {model.name} cannot be read") from exc
    if not matches:
        raise ModelUnavailable(f"OCR model file {model.name} does not match its pinned hash")
    return path


def fetch(directory: Path) -> list[Path]:
    """Download every shipped model into ``directory``, checking each hash; a file already there and matching is
    kept. Raises on a mismatch, leaving no partial file behind."""
    directory.mkdir(parents=True, exist_ok=True)
    out = []
    for model in SHIPPED:
        target = directory / model.name
        if target.is_file() and _sha256(target) == model.sha256:
            out.append(target)
            continue
        partial = target.with_suffix(".partial")
        with urllib.request.urlopen(model.url, timeout=300) as response, partial.open("wb") as fh:
            while block := response.read(1 << 20):
                fh.write(block)
        if _sha256(partial) != model.sha256:
            partial.unlink()
            raise ModelUnavailable(f"downloaded {model.name} does not match its pinned hash")
        partial.replace(target)
        out.append(target)
    return out


def tesseract_env() -> dict[str, str]:
    """The environment every Tesseract run gets: the reads and the check of its models alike, so the folder checked
    (``tessdata_dir``) is the one read from (no ``TESSDATA_PREFIX`` of the service's moves either)."""
    return {"PATH": os.environ.get("PATH", ""), "OMP_THREAD_LIMIT": "1", "LC_ALL": "C"}


def tessdata_dir() -> Path | None:
    """The folder Tesseract reads its language models from, as ``tesseract --list-langs`` names it."""
    import subprocess

    path = shutil.which("tesseract")
    if path is None:
        return None
    try:
        out = subprocess.run([path, "--list-langs"], capture_output=True, text=True, timeout=30, check=False,
                             env=tesseract_env())
    except (OSError, subprocess.TimeoutExpired):
        return None
    first = (out.stdout or out.stderr).splitlines()[:1]
    return Path(first[0].split('"')[1]) if first and first[0].count('"') >= 2 else None


def hindi_problem() -> str | None:
    """Why Tesseract cannot read Hindi with the pinned model here, or None."""
    folder = tessdata_dir()
    if folder is None:
        return "tesseract cannot list its languages"
    try:
        checked_path(TESSERACT_HINDI, folder)
    except ModelUnavailable:
        return "Tesseract's Hindi model (tesseract-ocr-hin) is missing or altered"
    return None


def engine_problems(directory: Path) -> list[str]:
    """What keeps a CPU OCR engine from running here: Tesseract (the fallback and the Hindi reader) on PATH with its
    pinned Hindi model, every module in ``ENGINE_MODULES`` importable, OnnxTR's pinned models in ``directory``,
    RapidOCR's models in its wheel. Empty when every engine can run."""
    problems = [] if shutil.which("tesseract") else ["tesseract is not on PATH"]
    if not problems and (hindi := hindi_problem()):
        problems.append(hindi)
    imported = {}
    # OCRmyPDF's import installs a log record factory for the whole process (every record gains ``pageno``); the
    # check only asks whether the modules import, so it leaves the process's logging as it found it.
    record_factory = logging.getLogRecordFactory()
    try:
        for name in ENGINE_MODULES:
            try:
                imported[name] = importlib.import_module(name)
            except Exception:  # a broken native library fails the import with its own error, not only ImportError
                problems.append(f"{name} cannot be imported")
    finally:
        logging.setLogRecordFactory(record_factory)
    for model in SHIPPED:
        try:
            checked_path(model, directory)
        except ModelUnavailable:
            problems.append(f"OnnxTR model {model.name} is missing or altered")
    if "rapidocr" in imported:
        bundled = Path(imported["rapidocr"].__file__).with_name("models")
        problems.extend(f"RapidOCR model {n} is missing" for n in RAPIDOCR_BUNDLED if not (bundled / n).is_file())
    return problems


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in ("fetch", "verify", "engines"):
        sys.exit("usage: python -m app.modules.ocr.models fetch|verify|engines [DIR]")
    folder = Path(sys.argv[2]) if len(sys.argv) > 2 else model_dir()
    if sys.argv[1] == "fetch":
        for path in fetch(folder):
            sys.stdout.write(f"{path}\n")
    elif sys.argv[1] == "engines":
        if missing := engine_problems(folder):
            sys.exit("OCR engines missing: " + "; ".join(missing))
    else:
        for model in SHIPPED:
            sys.stdout.write(f"{checked_path(model, folder)}\n")

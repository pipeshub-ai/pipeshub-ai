"""OCRia-nano-1: an optional ``cpu_local`` engine. Off by default; nothing of it ships with PipesHub.

Its weights are under the **OCRia-nano-1 Model License**, a modified Open RAIL-M licence
(https://huggingface.co/llamaindex/OCRia-nano-1), not an open-source licence. Among other terms it restricts
commercial use by organisations above its revenue or funding thresholds and use as part of a competing
document-parsing service, except for research. An admin enables it only if their organisation meets those terms:

    python -m app.modules.ocr.ocria enable --accept-license [--from DIR]

That installs the LiteParse runtime (Apache-2.0, from the hashed ``liteparse/package-lock.json`` next to this file)
and downloads the weights into ``OCR_OCRIA_DIR``; ``--from`` installs them from a folder for an air-gapped host.
The engine is then used only while ``OCR_OCRIA_ENABLED=true`` and the acceptance record, the runtime and the weights
are all present. Anything missing keeps the default engines.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from app.modules.ocr.provider import OcrBackendError
from app.modules.ocr.render import RenderRefused, page_images
from app.modules.ocr.result import (
    OcrIdentity,
    OcrLine,
    OcrPage,
    OcrResult,
    OcrWord,
    normalized_box,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.modules.ocr.limits import OcrLimits

ENABLED_ENV: Final = "OCR_OCRIA_ENABLED"
DIR_ENV: Final = "OCR_OCRIA_DIR"
DEFAULT_DIR: Final = "/data/pipeshub/ocr/ocria"
LICENSE_ID: Final = "ocria-nano-1-license"
LICENSE_URL: Final = "https://huggingface.co/llamaindex/OCRia-nano-1"
LICENSE_NOTICE: Final = (
    "OCRia-nano-1's weights are licensed under the OCRia-nano-1 Model License (a modified Open RAIL-M licence), "
    f"{LICENSE_URL}. It is not an open-source licence: it restricts commercial use by organisations above its "
    "revenue or funding thresholds and use as part of a competing document-parsing service, except for research. "
    "Enable it only if your organisation meets its terms."
)
MARKER: Final = "ENABLED.json"
MODEL_PACKAGE: Final = "ocria-nano"
# Rendered pages handed to LiteParse per run; each run's pixels are let go before the next pages render.
BATCH_PAGES: Final = 8
LOCK_DIR: Final = Path(__file__).with_name("liteparse")


@dataclass(frozen=True)
class OcriaStatus:
    ready: bool
    # "off", "license_not_accepted", "runtime_missing", "models_missing" or "ready".
    reason: str


def ocria_dir(env: Mapping[str, str] | None = None) -> Path:
    return Path((env or os.environ).get(DIR_ENV) or DEFAULT_DIR)


def lit_path(directory: Path) -> Path:
    return directory / "runtime" / "node_modules" / ".bin" / "lit"


def ocria_status(env: Mapping[str, str] | None = None) -> OcriaStatus:
    """Whether OCRia-nano-1 may read pages now. Off unless the switch is on and every part is installed."""
    env = env if env is not None else os.environ
    if (env.get(ENABLED_ENV) or "").strip().lower() != "true":
        return OcriaStatus(False, "off")
    directory = ocria_dir(env)
    try:
        record = json.loads((directory / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return OcriaStatus(False, "license_not_accepted")
    if not isinstance(record, dict) or record.get("license") != LICENSE_ID or record.get("accepted") is not True:
        return OcriaStatus(False, "license_not_accepted")
    if not lit_path(directory).is_file():
        return OcriaStatus(False, "runtime_missing")
    if not (directory / "models" / MODEL_PACKAGE).is_dir():
        return OcriaStatus(False, "models_missing")
    return OcriaStatus(True, "ready")


def _spread(text: str, box: tuple[float, float, float, float], confidence: float | None) -> list[OcrWord]:
    tokens = text.split()
    total = max(1, sum(len(t) + 1 for t in tokens) - 1)
    words, cursor = [], 0
    for token in tokens:
        a = box[0] + (box[2] - box[0]) * cursor / total
        b = box[0] + (box[2] - box[0]) * (cursor + len(token)) / total
        words.append(OcrWord(token, normalized_box(a, box[1], b, box[3]), confidence))
        cursor += len(token) + 1
    return words


def page_from_items(page: Mapping[str, object], page_number: int) -> OcrPage:
    """One page of LiteParse's JSON (line items in points of the page, top-left origin) as an ``OcrPage``. OCRia
    gives line boxes; words are placed along their line in proportion to their length."""
    width, height = float(page["width"]), float(page["height"])  # type: ignore[arg-type]
    lines = []
    for item in page.get("text_items") or []:  # type: ignore[union-attr]
        text = str(item.get("text") or "").strip()
        if not text or width <= 0 or height <= 0:
            continue
        x, y, w, h = (float(item[k]) for k in ("x", "y", "width", "height"))
        box = normalized_box(x / width, y / height, (x + w) / width, (y + h) / height)
        confidence = item.get("confidence")
        words = _spread(text, box, float(confidence) if confidence is not None else None)
        if words:
            lines.append(OcrLine(tuple(words), box))
    return OcrPage(page_number, tuple(lines))


def ocria_identity() -> OcrIdentity:
    return OcrIdentity.of("cpu_local", "ocria-nano-1", "liteparse-2.22.0")


def ocria_pages(pdf: bytes, page_numbers: Sequence[int], limits: OcrLimits, deadline_s: float, directory: str) -> OcrResult:
    """Read ``page_numbers`` with OCRia-nano-1 through the LiteParse CLI. Module level: it runs in a parse worker.

    The pages are rendered first and handed over as pictures only, so LiteParse always reads the pixels and never a
    text layer the page may carry."""
    started = time.monotonic()
    folder = Path(directory)
    lit = lit_path(folder)
    if not lit.is_file():
        raise OcrBackendError("the LiteParse runtime for OCRia-nano-1 is not installed")
    pages: list[OcrPage] = []
    failed: list[int] = []
    refused: list[tuple[int, str]] = []
    numbers: list[int] = []
    images: list[tuple[object, int]] = []

    def read_batch() -> None:
        """Hand the pages rendered so far to LiteParse in one PDF, then let their pixels go."""
        if not images:
            return
        with tempfile.TemporaryDirectory(prefix="ocria-") as work:
            source, target = os.path.join(work, "in.pdf"), os.path.join(work, "out.json")
            first, dpi = images[0]
            first.save(source, "PDF", resolution=dpi, save_all=True, append_images=[im for im, _ in images[1:]])  # type: ignore[attr-defined]
            images.clear()
            env = {"PATH": os.environ.get("PATH", ""), "HOME": work, "LITEPARSE_MODEL_DIR": str(folder / "models")}
            left = max(1.0, deadline_s - (time.monotonic() - started))
            try:
                done = subprocess.run(
                    [str(lit), "parse", source, "--format", "json", "--ocr-backend", MODEL_PACKAGE, "-o", target],
                    env=env, capture_output=True, timeout=left, check=False,
                )
            except subprocess.TimeoutExpired:
                failed.extend(numbers)
                numbers.clear()
                return
            try:
                if done.returncode != 0 or not os.path.exists(target):
                    raise OcrBackendError(f"LiteParse exited with {done.returncode}")
                parsed = json.loads(Path(target).read_text(encoding="utf-8")).get("pages") or []
            except (OcrBackendError, ValueError, OSError) as exc:
                if not pages:  # nothing read yet: the engine cannot run here, a backend error as before
                    raise OcrBackendError(str(exc)) from exc
                failed.extend(numbers)  # pages already read are kept; this batch's are listed
                numbers.clear()
                return
        read = [page_from_items(page, numbers[i]) for i, page in enumerate(parsed) if i < len(numbers)]
        pages.extend(read)
        failed.extend(n for n in numbers if n not in {p.page_number for p in read})
        numbers.clear()

    # At most BATCH_PAGES rendered pages are held at once: a 300-page scan at the pixel cap would otherwise keep
    # gigabytes of pixels until the PDF for LiteParse is written.
    for number, image, dpi in page_images(pdf, page_numbers, limits, deadline_s):
        if isinstance(image, RenderRefused):
            failed.append(number)
            refused.append((number, image.reason))
        elif image is None:
            failed.append(number)
        else:
            numbers.append(number)
            images.append((image, dpi))
            if len(images) >= BATCH_PAGES:
                read_batch()
    read_batch()
    return OcrResult(ocria_identity(), tuple(pages), tuple(sorted(failed)), tuple(refused))


class OcriaProvider:
    """``OcrProvider`` for OCRia-nano-1; built only while ``ocria_status()`` is ready."""

    def __init__(self, limits: OcrLimits, directory: Path) -> None:
        self._limits = limits
        self._directory = directory

    @property
    def identity(self) -> OcrIdentity:
        return ocria_identity()

    async def recognize(
        self, pdf: bytes, page_numbers: Sequence[int], *, timeout_s: float, script: str | None = None
    ) -> OcrResult:
        from app.modules.parsers import parse_pool
        from app.services.resource_governor.kinds import ParseKind

        return await parse_pool.submit(
            ocria_pages, pdf, list(page_numbers), self._limits, timeout_s, str(self._directory),
            label="ocr-ocria", size=len(pdf), timeout=timeout_s + 30.0, kind=ParseKind.RENDER,
        )


def enable(directory: Path, *, accept_license: bool, from_dir: str | None = None) -> None:
    """Install the LiteParse runtime and the OCRia-nano-1 weights into ``directory`` and record the acceptance."""
    sys.stdout.write(f"{LICENSE_NOTICE}\n")
    if not accept_license:
        raise SystemExit("Not enabled: pass --accept-license once your organisation meets the licence's terms.")
    runtime = directory / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    for name in ("package.json", "package-lock.json"):
        shutil.copyfile(LOCK_DIR / name, runtime / name)
    subprocess.run(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=runtime, check=True)
    pull = [str(lit_path(directory)), "models", "pull", MODEL_PACKAGE]
    if from_dir:
        pull += ["--from", from_dir]
    env = {**os.environ, "LITEPARSE_MODEL_DIR": str(directory / "models")}
    subprocess.run(pull, env=env, check=True)
    record = {
        "license": LICENSE_ID, "licenseUrl": LICENSE_URL, "accepted": True,
        "acceptedAt": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"), "modelPackage": MODEL_PACKAGE,
    }
    (directory / MARKER).write_text(json.dumps(record, indent=2), encoding="utf-8")
    sys.stdout.write(f"OCRia-nano-1 installed in {directory}. Set {ENABLED_ENV}=true and restart the indexing service to use it.\n")


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or args[0] != "enable":
        sys.exit("usage: python -m app.modules.ocr.ocria enable --accept-license [--from DIR]")
    source_dir = args[args.index("--from") + 1] if "--from" in args else None
    enable(ocria_dir(), accept_license="--accept-license" in args, from_dir=source_dir)

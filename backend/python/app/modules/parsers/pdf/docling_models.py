"""The two models Docling's PDF pipeline loads: their pins, the image build step, and the air-gap fill command.

The app image carries both models (and both TableFormer modes) in ``/opt/pipeshub/docling-models``, so the first PDF
parse makes no Hugging Face request and an install with no route out parses PDFs with no model-fill step. The parser
reads that directory through Docling's ``artifacts_path``; see ``docling_processor._baked_artifacts_path``.

    python -m app.modules.parsers.pdf.docling_models            # report the baked models, or fill the HF cache
    python -m app.modules.parsers.pdf.docling_models verify [DIR]  # check a directory against the pins below
    python -m app.modules.parsers.pdf.docling_models bake DIR [--licences DIR]   # image build step
    python -m app.modules.parsers.pdf.docling_models load DIR   # build the PDF pipeline from DIR once; exit 1 if it fails
                                                       # (--licences: deployment/docling-models/LICENSES, when run outside the image build)

Fill the cache only for an image built with ``BUNDLE_DOCLING_MODELS=0``, or with ``PIPESHUB_DOCLING_MODELS_DIR=off``:
run it once with a route out, against the volume the install mounts at HF_HOME (Compose: ``pipeshub_hf_cache``), then
start the install with ``HF_HUB_OFFLINE=1``. It builds the same converter the parser uses, so the cache holds exactly
what the service will look for. Prints each model repository available; exits 1 when the pipeline could not be built.

Top-level imports are the standard library only: the image build stage runs this file on its own.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_DIR = "/opt/pipeshub/docling-models"
MODELS_DIR_ENV = "PIPESHUB_DOCLING_MODELS_DIR"
TABLE_MODES = ("accurate", "fast")
# ``bake`` reads the Hugging Face token from this file (a build secret), never from the environment.
TOKEN_FILE = "/run/secrets/HF_TOKEN"


@dataclass(frozen=True)
class FilePin:
    """One file of a model: its size and its sha256 (``None`` skips the hash; every pinned file has one)."""

    size: int
    sha256: str | None = None


@dataclass(frozen=True)
class ModelPin:
    repo_id: str
    folder: str  # Docling's cache folder name for the repository: <artifacts_path>/<folder>
    revision: str  # a 40-hex commit, never a branch or a tag
    upstream_ref: str  # what Docling itself asks the Hub for (``main``, a tag)
    files: dict[str, FilePin]
    licence: str
    licence_file: str
    card_url: str
    card: str = "README.md"  # the model card, downloaded beside the files but not required
    modes: dict[str, tuple[str, ...]] = field(default_factory=dict)  # TableFormer: mode -> the files it needs

    def required(self, mode: str) -> tuple[str, ...]:
        """The files the pipeline needs for table mode *mode*."""
        return self.modes[mode] if self.modes else tuple(self.files)


_TF = "model_artifacts/tableformer"
DOCLING_PDF_MODELS: tuple[ModelPin, ...] = (
    ModelPin(
        repo_id="docling-project/docling-layout-heron",
        folder="docling-project--docling-layout-heron",
        revision="8f39ad3c0b4c58e9c2d2c84a38465abf757272d8",
        upstream_ref="main",
        files={
            "config.json": FilePin(3268, "fdea30805ce2f5666b147fca941dcdd27ad468e27d6ed21902207d3da056a97d"),
            "preprocessor_config.json": FilePin(444, "cd38cd59999e7a95d68e487fbe5132df3d4e5c32a0836add57e6126ba0c4eaf1"),
            "model.safetensors": FilePin(
                171658996, "00333a43451945aaf89db8ca9c0a17e75d1537c17db60fdb91aa95f4c7929e0c"
            ),
        },
        licence="Apache-2.0",
        licence_file="LICENSES/Apache-2.0.txt",
        card_url="https://huggingface.co/docling-project/docling-layout-heron",
    ),
    ModelPin(
        repo_id="docling-project/docling-models",
        folder="docling-project--docling-models",
        revision="fc0f2d45e2218ea24bce5045f58a389aed16dc23",
        upstream_ref="v2.3.0",
        files={
            f"{_TF}/accurate/tm_config.json": FilePin(
                7060, "984e122ceb8ccf84d84c9d2882f6f2302a44b4f1e577babd6289892c36f3cffd"
            ),
            f"{_TF}/accurate/tableformer_accurate.safetensors": FilePin(
                212758388, "2a7d6c924b3cd12fb99a09280ca9c33a89c5d60b93253617d2e088c1a40374d9"
            ),
            f"{_TF}/fast/tm_config.json": FilePin(
                7060, "dca6762508dddfae6d57d6cb4ef822c6000119dff0f3b6489db7413118c2622a"
            ),
            f"{_TF}/fast/tableformer_fast.safetensors": FilePin(
                145453276, "3119563aab5a7c96fda4d621119b63fd8806272b86c30936d15507616422f718"
            ),
        },
        licence="CDLA-Permissive-2.0",
        licence_file="LICENSES/CDLA-Permissive-2.0.txt",
        card_url="https://huggingface.co/docling-project/docling-models",
        modes={
            "accurate": (f"{_TF}/accurate/tm_config.json", f"{_TF}/accurate/tableformer_accurate.safetensors"),
            "fast": (f"{_TF}/fast/tm_config.json", f"{_TF}/fast/tableformer_fast.safetensors"),
        },
    ),
)

# The full licence texts shipped beside the models (``deployment/docling-models/LICENSES``): file name -> sha256.
LICENCE_TEXTS: dict[str, str] = {
    "Apache-2.0.txt": "074e6e32c86a4c0ef8b3ed25b721ca23aca83df277cd88106ef7177c354615ff",
    "CDLA-Permissive-2.0.txt": "4531a67d443284d93ffed0803df5b10634aff21c3d77e381f2d48af01d875868",
}
NOTICE = "NOTICE"


def _as_docling_reads(value: str) -> str:
    """A directory setting as the path Docling opens: ``~`` expanded (its pipelines call ``expanduser``) and made
    absolute against this process's working directory, so a check run elsewhere (a child process started in
    another directory) still reads the same directory."""
    return os.path.abspath(os.path.expanduser(value))


def operator_artifacts_path() -> str:
    """Docling's own ``DOCLING_ARTIFACTS_PATH``, read as Docling does (the name is case-insensitive, ``~`` expanded),
    as an absolute path; empty when unset or blank."""
    for key, value in os.environ.items():
        if key.upper() == "DOCLING_ARTIFACTS_PATH" and value.strip():
            return _as_docling_reads(value.strip())
    return ""


def models_dir_setting() -> str:
    """``PIPESHUB_DOCLING_MODELS_DIR`` as an absolute path (``~`` expanded), ``off`` as it is, and an empty value
    read as unset."""
    value = (os.environ.get(MODELS_DIR_ENV) or "").strip()
    return value if not value or is_off(value) else _as_docling_reads(value)


def is_off(setting: str | None = None) -> bool:
    return (models_dir_setting() if setting is None else setting).lower() == "off"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def complete(directory: str | os.PathLike[str], mode: str) -> bool:
    """Whether every file the PDF pipeline needs for table mode *mode* is in *directory*, at its pinned size and readable by this
    process (a mount can let it list and stat the files but not open them)."""
    root = Path(directory)
    for model in DOCLING_PDF_MODELS:
        for name in model.required(mode):
            path = root / model.folder / name
            try:
                info = path.stat()
                if not stat.S_ISREG(info.st_mode) or info.st_size != model.files[name].size:
                    return False
                path.open("rb").close()
            except OSError as error:
                # A lack of memory says nothing about the directory; read as missing, the process would keep the Hub.
                if error.errno == errno.ENOMEM:
                    raise
                return False
    return True


def _unreadable(label: str, error: OSError | UnicodeDecodeError) -> str:
    """A file that cannot be read is a problem with the directory, not a crash. A lack of memory is neither: it is raised."""
    if isinstance(error, OSError) and error.errno == errno.ENOMEM:
        raise error
    return f"{label}: unreadable ({type(error).__name__})"


def _expected_extras(model: ModelPin) -> set[str]:
    return {f"{model.folder}/{model.card}"}


def verify(directory: str | os.PathLike[str], *, hashes: bool = True) -> list[str]:
    """What is wrong with *directory* against the pins: a missing file, a wrong size or sha256, an extra file, a
    missing or altered licence text or notice. ``[]`` when it is as ``bake`` leaves it."""
    root = Path(directory)
    try:
        return _verify(root, hashes=hashes)
    except OSError as error:  # a directory that cannot be listed or traversed is a finding, not a crash
        return [_unreadable(root.name or str(root), error)]


def _verify(root: Path, *, hashes: bool) -> list[str]:
    problems: list[str] = []
    if not root.is_dir():
        return [f"{root}: not a directory"]
    allowed: set[str] = {NOTICE}
    allowed |= {f"LICENSES/{name}" for name in LICENCE_TEXTS}
    for model in DOCLING_PDF_MODELS:
        allowed |= {f"{model.folder}/{name}" for name in model.files}
        allowed |= _expected_extras(model)
        for name, pin in model.files.items():
            path = root / model.folder / name
            label = f"{model.folder}/{name}"
            if not path.is_file():
                problems.append(f"{label}: missing")
                continue
            try:
                size = path.stat().st_size
                if size != pin.size:
                    problems.append(f"{label}: size {size}, expected {pin.size}")
                elif hashes and pin.sha256 is not None and (actual := _sha256(path)) != pin.sha256:
                    problems.append(f"{label}: sha256 {actual}, expected {pin.sha256}")
            except OSError as error:
                problems.append(_unreadable(label, error))
    for name, expected in LICENCE_TEXTS.items():
        path = root / "LICENSES" / name
        if not path.is_file():
            problems.append(f"LICENSES/{name}: missing")
            continue
        try:
            if (actual := _sha256(path)) != expected:
                problems.append(f"LICENSES/{name}: sha256 {actual}, expected {expected}")
        except OSError as error:
            problems.append(_unreadable(f"LICENSES/{name}", error))
    notice = root / NOTICE
    if not notice.is_file():
        problems.append(f"{NOTICE}: missing")
    else:
        try:
            if notice.read_text() != notice_text():
                problems.append(f"{NOTICE}: not the text bake writes")
        except (OSError, UnicodeDecodeError) as error:
            problems.append(_unreadable(NOTICE, error))
    for path in sorted(p for p in root.rglob("*") if p.is_file() or p.is_symlink()):
        relative = path.relative_to(root).as_posix()
        if relative not in allowed:
            problems.append(f"{relative}: not a pinned file")
    return problems


def notice_text() -> str:
    lines = [
        "The Docling PDF pipeline loads the two models in this directory. Each is published by its owner under the",
        "licence named here; the full text of each licence is in LICENSES/.",
        "",
    ]
    for model in DOCLING_PDF_MODELS:
        lines += [
            f"{model.repo_id}",
            f"  commit:  {model.revision}",
            f"  licence: {model.licence} ({model.licence_file})",
            f"  card:    {model.card_url}",
            "",
        ]
    return "\n".join(lines)


def _token() -> str | None:
    try:
        text = Path(TOKEN_FILE).read_text().strip()
    except OSError:
        return None
    return text or None


def _download(model: ModelPin, target: Path, token: str | None) -> None:
    from huggingface_hub import snapshot_download

    patterns = [*model.files, model.card]
    for attempt in range(3):
        try:
            snapshot_download(
                repo_id=model.repo_id,
                revision=model.revision,
                local_dir=str(target),
                allow_patterns=patterns,
                token=token if token else False,  # no token: none at all, not one from the environment or a login
            )
            return
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 ** (attempt + 1))


def _fix_metadata(root: Path, epoch: int) -> None:
    """Fixed mtimes and modes, so the layer's digest does not change with the build time."""
    paths = [*sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True), root]
    for path in paths:
        path.chmod(0o755 if path.is_dir() else 0o644)
        os.utime(path, (epoch, epoch))


def bake(
    directory: str | os.PathLike[str],
    licences: str | os.PathLike[str] | None = None,
    *,
    epoch: int | None = None,
) -> None:
    """Downloads the pinned files into *directory*, checks them, and adds the licence texts and ``NOTICE``.

    The token comes from the secret file ``/run/secrets/HF_TOKEN`` when it exists. Raises ``RuntimeError`` naming each
    problem when the result does not match the pins."""
    root = Path(directory)
    licences_dir = Path(licences) if licences is not None else Path(__file__).resolve().parent / "LICENSES"
    if epoch is None:
        epoch = int(os.environ.get("SOURCE_DATE_EPOCH") or 0)
    # Before any download: a missing or altered licence text must not cost two model downloads.
    for name, expected in LICENCE_TEXTS.items():
        source = licences_dir / name
        if not source.is_file() or _sha256(source) != expected:
            raise RuntimeError(f"licence text {name} in {licences_dir} is missing or does not match its pin")
    token = _token()
    root.mkdir(parents=True, exist_ok=True)
    for model in DOCLING_PDF_MODELS:
        target = root / model.folder
        _download(model, target, token)
        shutil.rmtree(target / ".cache", ignore_errors=True)
    (root / "LICENSES").mkdir(exist_ok=True)
    for name in LICENCE_TEXTS:
        shutil.copyfile(licences_dir / name, root / "LICENSES" / name)
    (root / NOTICE).write_text(notice_text())
    problems = verify(root)
    if problems:
        raise RuntimeError("the downloaded models do not match the pins:\n" + "\n".join(problems))
    _fix_metadata(root, epoch)


def fetch() -> list[str]:
    """Builds the PDF pipeline from the Hub (which downloads what it lacks) and returns the Docling repositories in
    the cache."""
    import importlib

    from docling.datamodel.base_models import InputFormat

    docling_processor = importlib.import_module("app.modules.parsers.pdf.docling_processor")
    # Whatever the image carries is not what this fills: the cache must hold what the pipeline asks the Hub for.
    docling_processor._baked_disabled = True
    docling_processor._get_converter().initialize_pipeline(InputFormat.PDF)
    return cached_docling_models()


def cached_docling_models() -> list[str]:
    from huggingface_hub.constants import HF_HUB_CACHE

    hub = Path(HF_HUB_CACHE)
    return sorted(p.name.removeprefix("models--").replace("--", "/") for p in hub.glob("models--docling-project--*"))


def _fill() -> int:
    directory = models_dir_setting() or DEFAULT_DIR
    if not is_off(directory) and all(complete(directory, mode) for mode in TABLE_MODES) and (
        directory == DEFAULT_DIR or not verify(directory)  # the parser hashes a directory the operator named, so does this
    ):
        for model in DOCLING_PDF_MODELS:
            print(f"{model.repo_id} (in the image)")  # noqa: T201 - CLI output
        return 0
    if operator_artifacts_path():
        print(  # noqa: T201 - CLI
            "DOCLING_ARTIFACTS_PATH is set, so Docling reads that directory and downloads nothing: unset it to fill the cache",
            file=sys.stderr,
        )
        return 1
    from app.utils.env_utils import hf_hub_offline

    if hf_hub_offline():
        print(  # noqa: T201 - CLI
            "HF_HUB_OFFLINE or TRANSFORMERS_OFFLINE is on: run this where the models can be downloaded",
            file=sys.stderr,
        )
        return 1
    try:
        models = fetch()
    except Exception as error:
        print(f"could not build Docling's PDF pipeline: {type(error).__name__}: {error}", file=sys.stderr)  # noqa: T201 - CLI
        return 1
    for model in models:
        print(model)  # noqa: T201 - CLI output
    return 0


# ``load``'s exit status when the pipeline ran out of memory while loading.
LOAD_OUT_OF_MEMORY_EXIT = 3


def load(directory: str | None) -> int:
    """Builds Docling's PDF pipeline from *directory* once, or from the Hugging Face cache when it is ``None``: 0 when
    it loads, 1 when it does not (``LOAD_OUT_OF_MEMORY_EXIT`` when it ran out of memory). ``complete`` checks names and sizes only, and the cache check only that files are
    there, so a damaged file passes those and fails here. The Private-mode check (``ai_mode/prefetch.py``) runs this
    in a child process with downloads off, so neither reaches the Hub."""
    import importlib
    import logging

    from docling.datamodel.base_models import InputFormat

    from app.utils.error_class import log_failure

    docling_processor = importlib.import_module("app.modules.parsers.pdf.docling_processor")
    try:
        docling_processor._build_converter((directory, "check", None)).initialize_pipeline(InputFormat.PDF)
    except Exception as error:
        # The model loader's text can quote file content: the line carries the class only.
        log_failure(logging.getLogger(__name__), "docling.models.load_failed", error, include_error_text=False)
        # The parser raises a lack of memory again instead of giving up the directory: the check must tell it apart.
        return LOAD_OUT_OF_MEMORY_EXIT if docling_processor._is_out_of_memory(error) else 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(argv or [])
    if not args:
        return _fill()
    command, rest = args[0], args[1:]
    if command == "verify" and len(rest) <= 1:
        directory = rest[0] if rest else (models_dir_setting() if not is_off() and models_dir_setting() else DEFAULT_DIR)
        problems = verify(directory)
        for problem in problems:
            print(problem, file=sys.stderr)  # noqa: T201 - CLI
        if not problems:
            print(f"{directory}: ok")  # noqa: T201 - CLI output
        return 1 if problems else 0
    if command == "load" and len(rest) <= 1:
        return load(rest[0] if rest else None)
    if command == "bake" and rest and (len(rest) == 1 or (len(rest) == 3 and rest[1] == "--licences")):
        try:
            bake(rest[0], rest[2] if len(rest) == 3 else None)
        except Exception as error:
            print(f"could not bake the models: {type(error).__name__}: {error}", file=sys.stderr)  # noqa: T201 - CLI
            return 1
        return 0
    print(__doc__, file=sys.stderr)  # noqa: T201 - CLI usage
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

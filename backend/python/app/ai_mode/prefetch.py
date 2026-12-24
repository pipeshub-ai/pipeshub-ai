"""The models a Private AI mode runs on: fetch them into the Hugging Face cache once, and check they are there.
(Docling's two models are the exception: when the image carries them, ``missing`` finds them there.)

    python -m app.ai_mode.prefetch [MODEL ...]   # download (needs a route to huggingface.co); MODEL adds an embedder
    python -m app.ai_mode.prefetch --check       # exit 1 and name what is missing (or Docling's models that do not load)

Both also check OnnxTR's OCR models (``app/modules/ocr/models.py``), which the image bakes into ``OCR_MODEL_DIR``
rather than the Hugging Face cache; the fetch downloads any missing there. Only models the fetch can download are
checked here: Tesseract's Hindi model comes from the image's OS package and is checked with the image
(``python -m app.modules.ocr.models engines``).

Both also cover the embedder the app will use when it is not the pinned one: the saved embedding entry's model when
the bundled server runs it, else the default model the app falls back to with none saved (``embedder_in_use``).
Settings that cannot be read within a few seconds count as none saved unless the caller says a store should hold
some: the installer passes ``PIPESHUB_PREFETCH_NEW_INSTALL=false`` for an existing install, and there both cover the
rest and exit 2, which certifies nothing about the embedder. ``true`` (a new install, whose store holds none yet) and
no value (a CI job or an image build, with no stack at all) cover the default model the app falls back to.

A Private mode makes no call to a public model hub at run time: ``process_monitor.sh`` turns the hub clients offline
(``HF_HUB_OFFLINE=1``), so the embedder, the reranker and Docling's layout and table models must already be in
HF_HOME, the model volume (Compose: ``pipeshub_hf_cache``). Run this once with a route out, in the app container
(``docker compose run --rm --no-deps --entrypoint /usr/local/bin/docker-entrypoint.sh -e HF_HUB_OFFLINE=
-e TRANSFORMERS_OFFLINE= pipeshub-ai sh -c 'cd /app/python && python -m app.ai_mode.prefetch'``: the service's own
entrypoint ignores the command, and a saved ``HF_HUB_OFFLINE=1`` would stop the download), or on
a connected machine with HF_HOME set to a folder you then copy into the volume. The embedder and the reranker are
pinned to the revisions their quality and latency were measured on.

Only the standard library is imported at module level: the embedding server imports this on start.
"""

from __future__ import annotations

import contextlib
import json
import os
import posixpath
import signal
import subprocess
import sys
import threading
import uuid
from enum import Enum
from pathlib import Path
from typing import Final, NamedTuple

from app.ai_mode.contract import InvalidAiModeEnv
from app.config.constants.ai_models import (
    LOCAL_EMBEDDING_PROVIDERS,
    PRIVATE_MODE_EMBEDDING_MODEL,
    PRIVATE_MODE_EMBEDDING_REVISION,
    embedder_in_use,
)

# In the app container the hub clients are held offline; the fetch is the one step that must reach the hub.
PREFETCH_COMMAND: Final = "cd /app/python && HF_HUB_OFFLINE= TRANSFORMERS_OFFLINE= python -m app.ai_mode.prefetch"

_RERANKER: Final = "cross-encoder/ettin-reranker-32m-v1"  # app.modules.reranker.local_model.CPU_RERANKER_MODEL
_RERANKER_REVISION: Final = "b33e5ceb5110773ea9cf5e00c9bedc83a8c2afdd"
_RERANKER_INT8: Final = ("openvino/openvino_model_qint8_quantized.xml", "openvino/openvino_model_qint8_quantized.bin")
PINNED_REVISIONS: Final = {PRIVATE_MODE_EMBEDDING_MODEL: PRIVATE_MODE_EMBEDDING_REVISION, _RERANKER: _RERANKER_REVISION}
# The repositories Docling's PDF pipeline (layout, TableFormer in either mode) loads: the revision Docling asks for and
# the files it reads there (a test keeps them equal to the installed Docling's).
_TABLEFORMER: Final = tuple(
    f"model_artifacts/tableformer/{mode}/{name}"
    for mode in ("accurate", "fast") for name in ("tm_config.json", f"tableformer_{mode}.safetensors")
)
DOCLING_FILES: Final = {
    "docling-project/docling-layout-heron": ("main", ("config.json", "model.safetensors", "preprocessor_config.json")),
    "docling-project/docling-models": ("v2.3.0", ("config.json", *_TABLEFORMER)),
}
DOCLING_REPOS: Final = tuple(DOCLING_FILES)
# Same as embedding_main.MODEL_DOWNLOAD_IGNORE_PATTERNS (a test keeps them equal): runtimes sentence-transformers
# never loads, plus the model card's images.
IGNORE_PATTERNS: Final = [
    "*.onnx", "*.msgpack", "*.h5", "*.tflite", "*.ot", "onnx/**", "openvino/**", "coreml/**",
]
# The file every sentence-transformers snapshot needs; it names the modules, each loaded from its own ``path`` (the
# root holds no model files when no module sits there, as in a word-embedding model).
_REQUIRED: Final = ("modules.json",)
# One of each group. An interrupted download leaves the files it finished, so the weights and tokenizer are looked for.
_WEIGHTS: Final = ("model.safetensors", "pytorch_model.bin", "model.safetensors.index.json", "pytorch_model.bin.index.json")
_TOKENIZER: Final = ("tokenizer.json", "tokenizer.model", "sentencepiece.bpe.model", "spiece.model", "vocab.txt", "vocab.json")
# What a module type (the class name in ``modules.json``) loads from its folder; Normalize and other types load nothing.
_MODULE_FILES: Final = {
    "Transformer": (("config.json",), _WEIGHTS, _TOKENIZER),
    "WordEmbeddings": (("wordembedding_config.json",), _WEIGHTS, ("whitespacetokenizer_config.json",
                       "phrasetokenizer_config.json", *_TOKENIZER)),
    "Pooling": (("config.json",),),
    "Dense": (("config.json",), _WEIGHTS),
    "LayerNorm": (("config.json",), _WEIGHTS),
}
# A store that answers does so in milliseconds; one not started yet is given up on quickly.
SETTINGS_READ_TIMEOUT_S: Final = 3.0
# The installer sets it: true for a new install (its settings store holds none yet), false for an existing one (a
# store should answer). Unset means no stack is known (a CI job, an image build): no store is needed.
NEW_INSTALL_ENV: Final = "PIPESHUB_PREFETCH_NEW_INSTALL"
# The exit status when every other model is there but the saved embedder could not be looked up.
UNRESOLVED_EXIT: Final = 2
# The check loads Docling's PDF models once from the directory it reads them from: a damaged file passes the size check,
# and an offline install cannot repair it later. Loading takes seconds to a minute on a CPU; this bounds a hung load.
DOCLING_LOAD_TIMEOUT_SECONDS: Final = 600
# The exit status when Docling's PDF models do not load and fetching the models cannot change that: the operator's
# DOCLING_ARTIFACTS_PATH (Docling reads it and nothing else), or a load that ran out of memory or did not finish, which
# the parser does not answer by switching to the model cache. The installer stops on it instead of fetching.
DOCLING_UNFIXABLE_EXIT: Final = 3


class DoclingLoad(Enum):
    """How a child's load of Docling's PDF pipeline ended."""

    LOADED = "loaded"
    REJECTED = "rejected"            # the models failed to load: the parser gives up that directory and reads the cache
    TIMED_OUT = "timed_out"          # the parser has no such limit: it would keep waiting on the directory
    OUT_OF_MEMORY = "out_of_memory"  # the parser raises this again rather than switching to the cache


class DoclingProblem(NamedTuple):
    message: str
    fetch_helps: bool  # whether filling the model cache lets Docling read its models


class UnresolvedSettings(RuntimeError):
    """The saved AI model settings cannot be read on an install that may have some: the embedder is unknown."""


def private_mode() -> bool:
    """Whether the deployment is held to a Private mode (``PIPESHUB_AI_MODE``). A value the contract would refuse
    counts as Private: the process refuses to start on it anyway, and nothing here may open the network for it."""
    return (os.getenv("PIPESHUB_AI_MODE") or "").strip() not in ("", "cloud")


def pinned_revision(model_name: str) -> str | None:
    """The revision a Private mode loads ``model_name`` at; ``None`` in cloud mode, which loads what it always did."""
    return PINNED_REVISIONS.get(model_name) if private_mode() else None


def docling_fix() -> str:
    """The remedy for a Docling model that is missing. With ``DOCLING_ARTIFACTS_PATH`` set Docling reads that
    directory only (and the fill command refuses to run), so the fix is to fill it or unset the variable."""
    from app.modules.parsers.pdf.docling_models import operator_artifacts_path

    directory = operator_artifacts_path()
    if directory:
        return f"fill the directory DOCLING_ARTIFACTS_PATH names ({directory}) or unset it"
    return PREFETCH_COMMAND


def missing_model_message(model_name: str) -> str:
    """The log line and error for a model that is not in the cache while hub downloads are off."""
    if model_name in DOCLING_REPOS:
        from app.modules.parsers.pdf.docling_models import operator_artifacts_path

        directory = operator_artifacts_path()
        if directory:
            return (
                f"Model '{model_name}' is not in the Docling models directory DOCLING_ARTIFACTS_PATH names "
                f"({directory}), which Docling reads instead of the model cache (HF_HOME). To fix: {docling_fix()}"
            )
    extra = "" if model_name in PINNED_REVISIONS or model_name in DOCLING_REPOS else f" {model_name}"
    return (
        f"Model '{model_name}' is not in the model cache (HF_HOME) and hub downloads are off (HF_HUB_OFFLINE=1, "
        f"always on in a Private AI mode). Fetch it where huggingface.co is reachable with: {PREFETCH_COMMAND}{extra}"
    )


def _snapshot(repo: str, revision: str | None, *, local_files_only: bool) -> str:
    from huggingface_hub import snapshot_download

    return snapshot_download(repo, revision=revision, ignore_patterns=IGNORE_PATTERNS, local_files_only=local_files_only)


def _keep_main(repo: str, revision: str) -> None:
    """Point ``repo``'s ``main`` at ``revision`` when the cache has no ``main`` yet. A snapshot fetched by commit writes
    no ref, and cloud mode loads ``main`` (``pinned_revision`` is ``None`` there), so with hub downloads off it could
    not find the model this fetch just stored. A ``main`` already in the cache is left as it is."""
    from huggingface_hub import constants
    from huggingface_hub.file_download import repo_folder_name

    ref = Path(constants.HF_HUB_CACHE) / repo_folder_name(repo_id=repo, repo_type="model") / "refs" / "main"
    if ref.exists():
        return
    ref.parent.mkdir(parents=True, exist_ok=True)
    # Written aside, then linked: ``main`` appears whole or not at all (a write cut short would leave an empty ref the
    # next fetch takes for a real one), and never over a ``main`` a download published since the check above.
    # A name of its own per call: process ids repeat across containers that share the cache, and a second writer to the
    # same name would truncate the file the first has already linked as ``main``.
    aside = ref.with_name(f".main.{uuid.uuid4().hex}")
    try:
        aside.write_text(revision)
        with contextlib.suppress(FileExistsError):
            os.link(aside, ref)
    finally:
        aside.unlink(missing_ok=True)


def fetch(extra_models: tuple[str, ...] = ()) -> None:
    """Download every Private-mode model (and ``extra_models``, at their current revision) into the cache."""
    from huggingface_hub import hf_hub_download
    from huggingface_hub.errors import EntryNotFoundError

    from app.modules.parsers.pdf.docling_models import fetch as fetch_docling

    for repo, revision in PINNED_REVISIONS.items():
        _snapshot(repo, revision, local_files_only=False)
        _keep_main(repo, revision)
    for name in _RERANKER_INT8:
        hf_hub_download(_RERANKER, name, revision=_RERANKER_REVISION)
    for repo in extra_models:
        _snapshot(repo, None, local_files_only=False)
        if not _cached(repo, None, "modules.json"):
            # Asked for alone, a file the repository lacks is recorded in the cache as absent: the check then tells a
            # plain checkpoint from a download cut short before its modules.json.
            with contextlib.suppress(EntryNotFoundError):
                hf_hub_download(repo, "modules.json")
    fetch_docling()


def _saved_settings() -> object:
    """The saved AI model settings, read from the configuration store; raises when they cannot be read in time."""
    import asyncio
    import logging

    from app.config.configuration_service import ConfigurationService
    from app.config.constants.service import config_node_constants
    from app.config.providers.encrypted_store import EncryptedKeyValueStore

    async def read() -> object:
        # Quiet: on a first install the store is not up yet, which is expected, not an error to show the operator.
        logger = logging.getLogger(f"{__name__}.settings")
        logger.propagate = False
        if not any(isinstance(h, logging.NullHandler) for h in logger.handlers):
            logger.addHandler(logging.NullHandler())
        service = ConfigurationService(logger=logger, key_value_store=EncryptedKeyValueStore(logger=logger))
        return await service.get_config(config_node_constants.AI_MODELS.value, use_cache=False, raise_on_error=True)

    result: dict[str, object] = {}

    def run() -> None:
        try:
            result["settings"] = asyncio.run(read())
        except Exception as error:
            result["error"] = error

    # A thread of its own, so a store that never answers cannot hold the installer past the timeout.
    reader = threading.Thread(target=run, name="prefetch-settings", daemon=True)
    reader.start()
    reader.join(SETTINGS_READ_TIMEOUT_S)
    if "settings" not in result:
        raise TimeoutError("the AI model settings could not be read") from result.get("error")  # type: ignore[arg-type]
    return result["settings"]


def embedder() -> str | None:
    """The model the app embeds with (``embedder_in_use``) when the bundled server runs it, else None. Settings that
    cannot be read count as none saved (the app's fallback, ``fallback_embedding_model``) unless the caller declared an
    existing install (``PIPESHUB_PREFETCH_NEW_INSTALL=false``); there this raises ``UnresolvedSettings``."""
    try:
        settings = _saved_settings()
    except Exception as error:
        if (os.getenv(NEW_INSTALL_ENV) or "").strip().lower() == "false":
            raise UnresolvedSettings("the saved AI model settings cannot be read") from error
        settings = None
        print(  # noqa: T201 - CLI
            "INFO no AI model settings can be read (a new install, or no stack here): "
            "the default embedding model is covered too",
            file=sys.stderr,
        )
    provider, model = embedder_in_use(settings)
    return model if provider in LOCAL_EMBEDDING_PROVIDERS else None


def _extra(embedding_model: str | None) -> tuple[str, ...]:
    return (embedding_model,) if embedding_model and embedding_model not in PINNED_REVISIONS else ()


def _cached(repo: str, revision: str | None, name: str) -> str | None:
    from huggingface_hub import try_to_load_from_cache

    path = try_to_load_from_cache(repo, name, revision=revision)
    return path if isinstance(path, str) else None


class _Unreadable(Exception):
    """A file the snapshot holds (``modules.json``, a shard index) cannot be read or parsed: it is there, but broken."""


def _loadable(repo: str, revision: str | None, extra: tuple[str, ...] = ()) -> bool:
    """Whether the snapshot holds what sentence-transformers loads: each module's config, weights (every shard of a
    sharded checkpoint) and tokenizer, plus ``extra``. A plain Transformers checkpoint, one the cache records as having
    no ``modules.json``, loads as one Transformer module at the root, then pooling that reads no file."""
    try:
        return _whole(repo, revision, extra)
    except _Unreadable:
        return False  # an unreadable or malformed modules.json or index: the model would not load either


def _whole(repo: str, revision: str | None, extra: tuple[str, ...] = ()) -> bool:
    """``_loadable``, but a ``modules.json`` or shard index that is there and cannot be read or parsed raises
    ``_Unreadable`` instead of counting as absent."""
    from huggingface_hub import _CACHED_NO_EXIST, try_to_load_from_cache

    plain = try_to_load_from_cache(repo, "modules.json", revision=revision) is _CACHED_NO_EXIST
    if not all(_cached(repo, revision, f) for f in (() if plain else _REQUIRED) + extra):
        return False
    try:
        modules = [{"type": "Transformer"}] if plain else json.loads(
            Path(_cached(repo, revision, "modules.json") or "").read_text()
        )
        for module in modules:
            folder = module.get("path") or ""
            for group in _MODULE_FILES.get(str(module.get("type") or "").rsplit(".", 1)[-1], ()):
                found = next((p for f in group if (p := _cached(repo, revision, posixpath.join(folder, f)))), None)
                if found is None:
                    return False
                if found.endswith(".index.json"):
                    shards = set(json.loads(Path(found).read_text())["weight_map"].values())
                    if not all(_cached(repo, revision, posixpath.join(folder, s)) for s in shards):
                        return False
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        raise _Unreadable(repo) from error
    return True


def cache_holds(model_name: str, revision: str | None) -> bool:
    """Whether ``model_name`` is on disk with every file sentence-transformers loads it from, at ``revision``: a
    failed offline load of such a model is not a missing model. A local directory counts as held (nothing to fetch),
    and so does a snapshot whose ``modules.json`` or shard index is there but cannot be read or parsed (a broken
    cache, which the fetch would not repair: it keeps files it already has). A name without an organisation is also
    looked up under ``sentence-transformers/``, where sentence-transformers itself may load it from. A name the cache
    cannot look up counts as not held. Reads the disk only."""
    if os.path.isdir(model_name):
        return True
    names = (model_name,) if "/" in model_name else (model_name, f"sentence-transformers/{model_name}")
    for name in names:
        try:
            if _whole(name, revision):
                return True
        except _Unreadable:
            return True
        except Exception:
            continue
    return False


def missing(embedding_model: str | None = None) -> list[str]:
    """The Private-mode models the cache cannot serve offline, and ``embedding_model`` when it is not a pinned one
    (at the revision a plain fetch stores). Reads the disk only."""
    gaps = [
        repo for repo, revision in PINNED_REVISIONS.items()
        if not _loadable(repo, revision, _RERANKER_INT8 if repo == _RERANKER else ())
    ]
    gaps.extend(repo for repo in _extra(embedding_model) if not _loadable(repo, None))
    served = _docling_served_from_disk()
    if served is None:
        gaps.extend(
            repo for repo, (revision, files) in DOCLING_FILES.items()
            if not all(_cached(repo, revision, f) for f in files)
        )
    elif not served:
        gaps.extend(DOCLING_REPOS)  # the loader reads the operator's directory only, whatever the cache holds
    return gaps


def _docling_served_from_disk() -> bool | None:
    """Where Docling reads its PDF models, as the parser chooses it (``docling_processor._baked_choice``): ``True``
    when the image's directory holds them, ``None`` when it reads the Hugging Face cache, and for the operator's
    ``DOCLING_ARTIFACTS_PATH`` (which it reads and nothing else) whether that directory holds them."""
    from app.modules.parsers.pdf import docling_models, docling_processor

    mode = docling_processor._table_mode_name()
    directory, source, _ = docling_processor._baked_choice(mode, remember=False)
    if source == "operator":
        return docling_models.complete(docling_models.operator_artifacts_path(), mode)
    return True if directory is not None else None


def _docling_disk_directory() -> tuple[str, str] | None:
    """``(directory, source)`` when Docling reads its PDF models from a directory that holds them (``source`` is
    ``"image"`` or ``"operator"``); ``None`` when it reads the cache or the directory lacks them (``missing`` says so)."""
    from app.modules.parsers.pdf import docling_models, docling_processor

    mode = docling_processor._table_mode_name()
    directory, source, _ = docling_processor._baked_choice(mode, remember=False)
    if source == "operator":
        operator = docling_models.operator_artifacts_path()
        return (operator, "operator") if docling_models.complete(operator, mode) else None
    return (directory, "image") if directory is not None else None


def _load_docling(directory: str | None) -> DoclingLoad:
    """Loads Docling's PDF pipeline from *directory* (the model cache when ``None``) in a child process, with downloads
    off, within ``DOCLING_LOAD_TIMEOUT_SECONDS``. The child's output is not shown: the model loader's text can quote
    file content. A child the kernel killed (SIGKILL, as the out-of-memory killer does) ran out of memory too."""
    from app.modules.parsers.pdf.docling_models import LOAD_OUT_OF_MEMORY_EXIT

    env = {**os.environ, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    # The child starts in another directory: a relative path would name a different directory there.
    where = [] if directory is None else [os.path.abspath(directory)]
    try:
        done = subprocess.run(
            [sys.executable, "-m", "app.modules.parsers.pdf.docling_models", "load", *where],
            cwd=Path(__file__).resolve().parents[2], env=env, capture_output=True, timeout=DOCLING_LOAD_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return DoclingLoad.TIMED_OUT
    if done.returncode == 0:
        return DoclingLoad.LOADED
    if done.returncode in (LOAD_OUT_OF_MEMORY_EXIT, -signal.SIGKILL):
        return DoclingLoad.OUT_OF_MEMORY
    return DoclingLoad.REJECTED


_DOCLING_LOAD_FAILURE = {
    DoclingLoad.REJECTED: "did not load",
    DoclingLoad.TIMED_OUT: f"did not load within {DOCLING_LOAD_TIMEOUT_SECONDS} seconds",
    DoclingLoad.OUT_OF_MEMORY: "ran out of memory while loading",
}


def docling_load_problem() -> DoclingProblem | None:
    """What is wrong with Docling's PDF models that are in the directory Docling reads but do not load; ``None`` when
    they load, or when Docling reads the cache. A damaged image directory whose models the cache also holds, and loads,
    is only noted: the parser falls back to the cache when the directory fails to load. It does not when the load runs
    out of memory or never finishes, so those fail the check whatever the cache holds."""
    found = _docling_disk_directory()
    if found is None:
        return None
    directory, source = found
    loaded = _load_docling(directory)
    if loaded is DoclingLoad.LOADED:
        return None
    what = _DOCLING_LOAD_FAILURE[loaded]
    if source == "operator":
        cause = "a file there is damaged or unreadable" if loaded is DoclingLoad.REJECTED else "it did not load"
        return DoclingProblem(
            f"Docling's PDF models in {directory} (DOCLING_ARTIFACTS_PATH) {what}: {cause}, and Docling reads that "
            f"directory only. To fix: {docling_fix()}",
            fetch_helps=False,
        )
    if loaded is not DoclingLoad.REJECTED:
        remedy = "give the app more memory" if loaded is DoclingLoad.OUT_OF_MEMORY else "check the disk that holds it"
        return DoclingProblem(
            f"Docling's PDF models in the image's directory {directory} {what}. The parser reads that directory at run "
            f"time and does not switch to the model cache for this, so PDF parsing may stall or fail. To fix: {remedy}, "
            f"or set PIPESHUB_DOCLING_MODELS_DIR=off and run: {PREFETCH_COMMAND}",
            fetch_helps=False,
        )
    # The parser falls back to the cache copy at run time: it must load, not only be there.
    cached = all(_cached(repo, revision, f) for repo, (revision, files) in DOCLING_FILES.items() for f in files)
    if cached and _load_docling(None) is DoclingLoad.LOADED:
        print(  # noqa: T201 - CLI
            f"NOTE Docling's PDF models in the image's directory {directory} {what}; the copy in the model cache "
            "(HF_HOME) is used instead. Pull the app image again to repair it",
            file=sys.stderr,
        )
        return None
    return DoclingProblem(
        f"Docling's PDF models in the image's directory {directory} {what}: a file there is damaged, and the model "
        f"cache (HF_HOME) has no copy that loads to use instead. To fix: pull the app image again, or set "
        f"PIPESHUB_DOCLING_MODELS_DIR=off and run: {PREFETCH_COMMAND}",
        fetch_helps=True,
    )


def _operator_docling_path() -> str:
    from app.modules.parsers.pdf.docling_models import operator_artifacts_path

    return operator_artifacts_path()


def ocr_gaps() -> list[str]:
    """OnnxTR's pinned model files missing from ``OCR_MODEL_DIR`` or not matching their hash. Reads the disk only."""
    from app.modules.ocr.models import SHIPPED, ModelUnavailable, checked_path

    gaps = []
    for model in SHIPPED:
        try:
            checked_path(model)
        except ModelUnavailable:
            gaps.append(model.name)
    return gaps


def ocr_missing_message(name: str) -> str:
    from app.modules.ocr.models import MODEL_DIR_ENV, model_dir

    return (
        f"OCR model file {name} is not in {model_dir()} ({MODEL_DIR_ENV}) or does not match its pinned hash. Fetch "
        f"it where its URL is reachable with: cd /app/python && python -m app.modules.ocr.models fetch {model_dir()}"
    )


def _done(gaps: list[str], *, unresolved: bool) -> int:
    if gaps:
        return 1
    if unresolved:
        print(  # noqa: T201 - CLI
            "the saved AI model settings cannot be read (is the stack's settings store running?), so the embedding "
            "model they name was not checked; run this again with the stack up",
            file=sys.stderr,
        )
        return UNRESOLVED_EXIT
    return 0


def main(argv: list[str]) -> int:
    unresolved = False
    try:
        used = embedder()
    except InvalidAiModeEnv as error:
        print(error, file=sys.stderr)  # noqa: T201 - CLI
        return 1
    except UnresolvedSettings:
        used, unresolved = None, True
    if argv[:1] == ["--check"]:
        gaps = missing(used)
        for repo in gaps:
            print(missing_model_message(repo), file=sys.stderr)  # noqa: T201 - CLI
        unfixable = False
        if not any(repo in DOCLING_REPOS for repo in gaps) and (problem := docling_load_problem()):
            print(problem.message, file=sys.stderr)  # noqa: T201 - CLI
            gaps.append("docling")
            unfixable = not problem.fetch_helps
        ocr = ocr_gaps()
        for name in ocr:
            print(ocr_missing_message(name), file=sys.stderr)  # noqa: T201 - CLI
        return DOCLING_UNFIXABLE_EXIT if unfixable else _done([*gaps, *ocr], unresolved=unresolved)
    from app.utils.env_utils import hf_hub_offline

    if hf_hub_offline():
        print("HF_HUB_OFFLINE is on: run this where huggingface.co is reachable", file=sys.stderr)  # noqa: T201 - CLI
        return 1
    try:
        fetch(tuple(dict.fromkeys((*argv, *_extra(used)))))
        if ocr_gaps():
            from app.modules.ocr.models import fetch as fetch_ocr
            from app.modules.ocr.models import model_dir

            fetch_ocr(model_dir())
    except Exception as error:
        print(f"could not fetch the models: {type(error).__name__}: {error}", file=sys.stderr)  # noqa: T201 - CLI
        return 1
    gaps = missing(used)
    for repo in gaps:
        print(f"still missing after the fetch: {repo}", file=sys.stderr)  # noqa: T201 - CLI
    if docling_artifacts_path := _operator_docling_path():
        # The check above is this environment's, where Docling reads that directory; the cache this fill wrote is not.
        print(  # noqa: T201 - CLI
            f"NOTE Docling's models were not put in the model cache: DOCLING_ARTIFACTS_PATH is set ({docling_artifacts_path}), "
            "so Docling read that directory. A copy of this cache serves Docling only where that path is set too; "
            "to fill the cache, unset it and run this again",
            file=sys.stderr,
        )
    ocr = ocr_gaps()
    for name in ocr:
        print(ocr_missing_message(name), file=sys.stderr)  # noqa: T201 - CLI
    return _done([*gaps, *ocr], unresolved=unresolved)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

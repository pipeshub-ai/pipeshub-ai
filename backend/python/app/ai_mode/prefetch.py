"""The models a Private AI mode runs on: fetch them into the Hugging Face cache once, and check they are there.

    python -m app.ai_mode.prefetch [MODEL ...]   # download (needs a route to huggingface.co); MODEL adds an embedder
    python -m app.ai_mode.prefetch --check       # exit 1 and name what is missing

A Private mode makes no call to a public model hub at run time: ``process_monitor.sh`` turns the hub clients offline
(``HF_HUB_OFFLINE=1``), so the embedder, the reranker and Docling's layout and table models must already be in
HF_HOME, the model volume (Compose: ``pipeshub_hf_cache``). Run this once with a route out, in the app container
(``docker compose run --rm --no-deps pipeshub-ai sh -c 'cd /app/python && python -m app.ai_mode.prefetch'``), or on
a connected machine with HF_HOME set to a folder you then copy into the volume. The embedder and the reranker are
pinned to the revisions their quality and latency were measured on.

Only the standard library is imported at module level: the embedding server imports this on start.
"""

from __future__ import annotations

import os
import sys
from typing import Final

from app.config.constants.ai_models import (
    PRIVATE_MODE_EMBEDDING_MODEL,
    PRIVATE_MODE_EMBEDDING_REVISION,
)

PREFETCH_COMMAND: Final = "cd /app/python && python -m app.ai_mode.prefetch"

_RERANKER: Final = "cross-encoder/ettin-reranker-32m-v1"  # app.modules.reranker.local_model.CPU_RERANKER_MODEL
_RERANKER_REVISION: Final = "b33e5ceb5110773ea9cf5e00c9bedc83a8c2afdd"
_RERANKER_INT8: Final = ("openvino/openvino_model_qint8_quantized.xml", "openvino/openvino_model_qint8_quantized.bin")
PINNED_REVISIONS: Final = {PRIVATE_MODE_EMBEDDING_MODEL: PRIVATE_MODE_EMBEDDING_REVISION, _RERANKER: _RERANKER_REVISION}
# The repositories Docling's PDF pipeline (layout, TableFormer) loads, at the revision Docling asks for.
DOCLING_REPOS: Final = ("docling-project/docling-layout-heron", "docling-project/docling-models")
# Same as embedding_main.MODEL_DOWNLOAD_IGNORE_PATTERNS (a test keeps them equal): runtimes sentence-transformers
# never loads, plus the model card's images.
IGNORE_PATTERNS: Final = [
    "*.onnx", "*.msgpack", "*.h5", "*.tflite", "*.ot", "onnx/**", "openvino/**", "coreml/**",
]
# Files whose presence means a sentence-transformers snapshot can load with no network.
_REQUIRED: Final = ("config.json", "modules.json", "tokenizer_config.json")


def private_mode() -> bool:
    """Whether the deployment is held to a Private mode (``PIPESHUB_AI_MODE``). A value the contract would refuse
    counts as Private: the process refuses to start on it anyway, and nothing here may open the network for it."""
    return (os.getenv("PIPESHUB_AI_MODE") or "").strip() not in ("", "cloud")


def pinned_revision(model_name: str) -> str | None:
    """The revision a Private mode loads ``model_name`` at; ``None`` in cloud mode, which loads what it always did."""
    return PINNED_REVISIONS.get(model_name) if private_mode() else None


def missing_model_message(model_name: str) -> str:
    """The log line and error for a model that is not in the cache while hub downloads are off."""
    extra = "" if model_name in PINNED_REVISIONS or model_name in DOCLING_REPOS else f" {model_name}"
    return (
        f"Model '{model_name}' is not in the model cache (HF_HOME) and hub downloads are off (HF_HUB_OFFLINE=1, "
        f"always on in a Private AI mode). Fetch it where huggingface.co is reachable with: {PREFETCH_COMMAND}{extra}"
    )


def _snapshot(repo: str, revision: str | None, *, local_files_only: bool) -> str:
    from huggingface_hub import snapshot_download

    return snapshot_download(repo, revision=revision, ignore_patterns=IGNORE_PATTERNS, local_files_only=local_files_only)


def fetch(extra_models: tuple[str, ...] = ()) -> None:
    """Download every Private-mode model (and ``extra_models``, at their current revision) into the cache."""
    from huggingface_hub import hf_hub_download

    from app.modules.parsers.pdf.docling_models import fetch as fetch_docling

    for repo, revision in PINNED_REVISIONS.items():
        _snapshot(repo, revision, local_files_only=False)
    for name in _RERANKER_INT8:
        hf_hub_download(_RERANKER, name, revision=_RERANKER_REVISION)
    for repo in extra_models:
        _snapshot(repo, None, local_files_only=False)
    fetch_docling()


def missing() -> list[str]:
    """The Private-mode models the cache cannot serve offline. Reads the disk only."""
    from huggingface_hub import try_to_load_from_cache

    from app.modules.parsers.pdf.docling_models import cached_docling_models

    gaps = []
    for repo, revision in PINNED_REVISIONS.items():
        files = _REQUIRED + (_RERANKER_INT8 if repo == _RERANKER else ())
        if not all(isinstance(try_to_load_from_cache(repo, f, revision=revision), str) for f in files):
            gaps.append(repo)
    cached = set(cached_docling_models())
    gaps.extend(repo for repo in DOCLING_REPOS if repo not in cached)
    return gaps


def main(argv: list[str]) -> int:
    if argv[:1] == ["--check"]:
        gaps = missing()
        for repo in gaps:
            print(missing_model_message(repo), file=sys.stderr)  # noqa: T201 - CLI
        return 1 if gaps else 0
    from app.utils.env_utils import hf_hub_offline

    if hf_hub_offline():
        print("HF_HUB_OFFLINE is on: run this where huggingface.co is reachable", file=sys.stderr)  # noqa: T201 - CLI
        return 1
    try:
        fetch(tuple(argv))
    except Exception as error:
        print(f"could not fetch the models: {type(error).__name__}: {error}", file=sys.stderr)  # noqa: T201 - CLI
        return 1
    gaps = missing()
    for repo in gaps:
        print(f"still missing after the fetch: {repo}", file=sys.stderr)  # noqa: T201 - CLI
    return 1 if gaps else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

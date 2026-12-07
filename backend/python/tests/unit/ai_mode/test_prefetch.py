"""The Private-mode model set: what is pinned, what the fetch downloads, what the check reports, and the fix it names."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from app.ai_mode import prefetch
from app.config.constants.ai_models import (
    PRIVATE_MODE_EMBEDDING_MODEL,
    PRIVATE_MODE_EMBEDDING_REVISION,
)
from app.modules.reranker.local_model import CPU_RERANKER_MODEL, CPU_RERANKER_REVISION

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("mode", ["cpu", " gpu_small ", "cpuu"])
def test_a_private_mode_loads_the_pinned_revisions(monkeypatch, mode) -> None:
    monkeypatch.setenv("PIPESHUB_AI_MODE", mode)
    assert prefetch.pinned_revision(PRIVATE_MODE_EMBEDDING_MODEL) == PRIVATE_MODE_EMBEDDING_REVISION
    assert prefetch.pinned_revision(CPU_RERANKER_MODEL) == CPU_RERANKER_REVISION
    assert prefetch.pinned_revision("BAAI/bge-large-en-v1.5") is None


@pytest.mark.parametrize("mode", [None, "", "  ", "cloud"])
def test_cloud_mode_pins_nothing(monkeypatch, mode) -> None:
    if mode is None:
        monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
    else:
        monkeypatch.setenv("PIPESHUB_AI_MODE", mode)
    assert prefetch.pinned_revision(PRIVATE_MODE_EMBEDDING_MODEL) is None


def test_the_fetch_skips_the_same_files_as_the_servers_own_download() -> None:
    from app import embedding_main

    assert prefetch.IGNORE_PATTERNS == embedding_main.MODEL_DOWNLOAD_IGNORE_PATTERNS


def test_the_message_names_the_command_and_adds_a_model_it_does_not_fetch_by_default() -> None:
    assert prefetch.missing_model_message(PRIVATE_MODE_EMBEDDING_MODEL).endswith(prefetch.PREFETCH_COMMAND)
    assert prefetch.missing_model_message("org/other").endswith(f"{prefetch.PREFETCH_COMMAND} org/other")
    for repo in prefetch.DOCLING_REPOS:
        assert prefetch.missing_model_message(repo).endswith(prefetch.PREFETCH_COMMAND)


def test_fetch_downloads_the_pinned_revisions_the_int8_reranker_files_and_doclings_models() -> None:
    with (
        patch("huggingface_hub.snapshot_download") as snapshot,
        patch("huggingface_hub.hf_hub_download") as single,
        patch("app.modules.parsers.pdf.docling_models.fetch") as docling,
    ):
        prefetch.fetch(("org/extra",))
    assert [(c.args[0], c.kwargs["revision"]) for c in snapshot.call_args_list] == [
        (PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION),
        (CPU_RERANKER_MODEL, CPU_RERANKER_REVISION),
        ("org/extra", None),
    ]
    assert all(c.kwargs["local_files_only"] is False for c in snapshot.call_args_list)
    assert {c.args[1] for c in single.call_args_list} == set(prefetch._RERANKER_INT8)
    assert all(c.kwargs["revision"] == CPU_RERANKER_REVISION for c in single.call_args_list)
    docling.assert_called_once_with()


def _cache(root: Path, repo: str, revision: str, files: tuple[str, ...]) -> None:
    snapshot = root / f"models--{repo.replace('/', '--')}" / "snapshots" / revision
    for name in files:
        (snapshot / name).parent.mkdir(parents=True, exist_ok=True)
        (snapshot / name).write_text("{}")


@pytest.fixture
def hub(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr("huggingface_hub.constants.HF_HUB_CACHE", str(tmp_path))
    monkeypatch.setattr("huggingface_hub.file_download.constants.HF_HUB_CACHE", str(tmp_path))
    return tmp_path


def _fill(hub: Path) -> None:
    _cache(hub, PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION, prefetch._REQUIRED)
    _cache(hub, CPU_RERANKER_MODEL, CPU_RERANKER_REVISION, prefetch._REQUIRED + prefetch._RERANKER_INT8)
    for repo in prefetch.DOCLING_REPOS:
        _cache(hub, repo, "abc", ("config.json",))


def test_the_check_passes_on_a_full_cache_and_names_each_gap(hub, capsys) -> None:
    _fill(hub)
    assert prefetch.missing() == []
    assert prefetch.main(["--check"]) == 0
    (hub / f"models--{CPU_RERANKER_MODEL.replace('/', '--')}" / "snapshots" / CPU_RERANKER_REVISION
     / prefetch._RERANKER_INT8[1]).unlink()
    import shutil

    shutil.rmtree(hub / "models--docling-project--docling-models")
    assert prefetch.missing() == [CPU_RERANKER_MODEL, "docling-project/docling-models"]
    assert prefetch.main(["--check"]) == 1
    assert prefetch.PREFETCH_COMMAND in capsys.readouterr().err


def test_another_revision_in_the_cache_does_not_count(hub) -> None:
    _fill(hub)
    _cache(hub, PRIVATE_MODE_EMBEDDING_MODEL, "0" * 40, prefetch._REQUIRED)
    import shutil

    shutil.rmtree(hub / f"models--{PRIVATE_MODE_EMBEDDING_MODEL.replace('/', '--')}" / "snapshots"
                  / PRIVATE_MODE_EMBEDDING_REVISION)
    assert prefetch.missing() == [PRIVATE_MODE_EMBEDDING_MODEL]


def test_the_fetch_refuses_to_run_offline(monkeypatch, capsys) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    with patch.object(prefetch, "fetch") as fetch:
        assert prefetch.main([]) == 1
    fetch.assert_not_called()
    assert "HF_HUB_OFFLINE" in capsys.readouterr().err


def test_a_failed_fetch_exits_1(monkeypatch, capsys) -> None:
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    with patch.object(prefetch, "fetch", side_effect=OSError("no route")):
        assert prefetch.main([]) == 1
    assert "OSError" in capsys.readouterr().err

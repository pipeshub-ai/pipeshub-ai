"""The Private-mode model set: what is pinned, what the fetch downloads, what the check reports, and the fix it names."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from app.ai_mode import prefetch
from app.config.constants.ai_models import (
    DEFAULT_EMBEDDING_MODEL,
    PRIVATE_MODE_EMBEDDING_MODEL,
    PRIVATE_MODE_EMBEDDING_REVISION,
)
from app.modules.reranker.local_model import CPU_RERANKER_MODEL, CPU_RERANKER_REVISION

if TYPE_CHECKING:
    from pathlib import Path

SAVED_BGE_M3 = {"embedding": [
    {"provider": "default", "isDefault": True, "configuration": {"model": PRIVATE_MODE_EMBEDDING_MODEL}},
]}


@pytest.fixture(autouse=True)
def saved_settings(monkeypatch) -> dict:
    """The install's saved AI model settings as the prefetch reads them; bge-m3 saved unless a test says otherwise."""
    box = {"settings": SAVED_BGE_M3}

    def read() -> object:
        if isinstance(box["settings"], BaseException):
            raise box["settings"]
        return box["settings"]

    monkeypatch.setattr(prefetch, "_saved_settings", read)
    return box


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


@pytest.mark.parametrize(
    ("settings", "used"),
    [
        (SAVED_BGE_M3, PRIVATE_MODE_EMBEDDING_MODEL),
        ({}, DEFAULT_EMBEDDING_MODEL),
        ({"embedding": []}, DEFAULT_EMBEDDING_MODEL),
        (TimeoutError("store not started"), DEFAULT_EMBEDDING_MODEL),
        ({"embedding": [{"provider": "default", "isDefault": True}]}, DEFAULT_EMBEDDING_MODEL),
        ({"embedding": [{"provider": "sentenceTransformers", "configuration": {"model": "org/st"}}]}, "org/st"),
        ({"embedding": [{"provider": "openAI", "isDefault": True, "configuration": {"model": "x"}}]}, None),
        ({"embedding": [{"provider": "default", "configuration": {"model": " BAAI/bge-m3 "}}]}, PRIVATE_MODE_EMBEDDING_MODEL),
        ({"embedding": [{"provider": "huggingFace", "configuration": {"model": "org/a,org/b"}}]}, "org/a"),
    ],
    ids=["saved-bge-m3", "none-saved", "empty", "unreadable", "entry-without-model", "sentence-transformers", "hosted",
         "padded-name", "legacy-comma-list"],
)
def test_the_embedder_covered_is_the_one_the_app_resolves(saved_settings, settings, used) -> None:
    """The prefetch follows the app's own rule: the saved entry, else the fallback the app embeds with when none is
    saved, which is also what settings that cannot be read count as."""
    saved_settings["settings"] = settings
    assert prefetch.embedder() == used


def test_with_no_embedding_model_saved_the_check_needs_the_fallback_the_app_loads(hub, saved_settings, capsys) -> None:
    _fill(hub)
    saved_settings["settings"] = {}

    assert prefetch.main(["--check"]) == 1
    assert DEFAULT_EMBEDDING_MODEL in capsys.readouterr().err
    _cache(hub, DEFAULT_EMBEDDING_MODEL, "f" * 40, prefetch._REQUIRED)
    (hub / f"models--{DEFAULT_EMBEDDING_MODEL.replace('/', '--')}" / "refs").mkdir()
    (hub / f"models--{DEFAULT_EMBEDDING_MODEL.replace('/', '--')}" / "refs" / "main").write_text("f" * 40)
    assert prefetch.main(["--check"]) == 0


def test_with_no_embedding_model_saved_the_fetch_downloads_the_fallback_too(saved_settings, monkeypatch) -> None:
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    saved_settings["settings"] = TimeoutError("store not started")
    with patch.object(prefetch, "fetch") as fetch, patch.object(prefetch, "missing", return_value=[]) as check:
        assert prefetch.main(["org/extra"]) == 0
    fetch.assert_called_once_with(("org/extra", DEFAULT_EMBEDDING_MODEL))
    check.assert_called_once_with(DEFAULT_EMBEDDING_MODEL)


def test_the_pinned_embedder_is_fetched_once_at_its_pin(saved_settings, monkeypatch) -> None:
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    with patch.object(prefetch, "fetch") as fetch, patch.object(prefetch, "missing", return_value=[]):
        assert prefetch.main([]) == 0
    fetch.assert_called_once_with(())


def test_a_store_that_never_answers_counts_as_unreadable_within_the_timeout(monkeypatch) -> None:
    import threading

    monkeypatch.undo()  # the real reader, with its store held forever
    release = threading.Event()

    class Hung:
        def __init__(self, logger) -> None:
            release.wait(30)
            raise RuntimeError("never answered")

    monkeypatch.setattr("app.config.providers.encrypted_store.EncryptedKeyValueStore", Hung)
    monkeypatch.setattr(prefetch, "SETTINGS_READ_TIMEOUT_S", 0.05)
    answer: list[str | None] = []
    caller = threading.Thread(target=lambda: answer.append(prefetch.embedder()), daemon=True)
    try:
        caller.start()
        caller.join(10)  # a hang backstop only: the answer comes after the 0.05 s read timeout
        # Answered while the store still hangs: the reader thread is left behind, not waited for.
        assert not caller.is_alive() and answer == [DEFAULT_EMBEDDING_MODEL]
        assert not release.is_set()
    finally:
        release.set()


def test_a_store_not_started_yet_logs_no_error_and_says_so_once(monkeypatch, capsys) -> None:
    """A first install runs the prefetch before its store starts: expected, so no ERROR line reaches the operator."""
    import logging
    import sys

    monkeypatch.undo()  # the real reader

    class NotStarted:
        def __init__(self, logger) -> None:
            pass

        async def get_key(self, *_a, **_k) -> object:
            raise ConnectionError("connection refused")

    monkeypatch.setattr("app.config.providers.encrypted_store.EncryptedKeyValueStore", NotStarted)
    assert prefetch.embedder() == DEFAULT_EMBEDDING_MODEL

    # The store's failure is logged to a logger of its own that reaches no handler the CLI prints.
    quiet = logging.getLogger(f"{prefetch.__name__}.settings")
    assert quiet.propagate is False
    printing = [h for h in quiet.handlers if isinstance(h, logging.StreamHandler) and h.stream in (sys.stderr, sys.stdout)]
    assert printing == [], quiet.handlers
    err = capsys.readouterr().err
    assert err.count("INFO the saved AI model settings cannot be read yet") == 1
    assert "ERROR" not in err and "Failed to get config" not in err


def test_the_store_read_is_given_a_few_seconds_at_most() -> None:
    """The installer runs the check and then the fetch on a first install, before the store starts: each waits this
    long for it, so it stays short (it was 15 s, about half the check's time)."""
    assert 0 < prefetch.SETTINGS_READ_TIMEOUT_S <= 3.0

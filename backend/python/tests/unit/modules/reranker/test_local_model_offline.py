"""The CPU reranker with hub downloads off: it loads from the cache, and a missing model fails with the fix named."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from app.ai_mode.prefetch import PREFETCH_COMMAND
from app.modules.reranker.local_model import (
    CPU_RERANKER_MODEL,
    CPU_RERANKER_REVISION,
    LocalReranker,
)


def test_offline_a_missing_model_fails_with_the_fetch_command_and_never_tries_the_hub(monkeypatch) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    cross_encoder = MagicMock(side_effect=OSError("not in cache"))
    with patch("sentence_transformers.CrossEncoder", cross_encoder):
        with pytest.raises(RuntimeError, match=PREFETCH_COMMAND.replace(".", r"\.")):
            LocalReranker(threads=1)._load(CPU_RERANKER_MODEL)
    # Only the cache-only load: no second, downloading attempt.
    assert cross_encoder.call_count == 1
    assert cross_encoder.call_args.kwargs["local_files_only"] is True
    assert cross_encoder.call_args.kwargs["revision"] == CPU_RERANKER_REVISION


def test_online_a_missing_model_is_still_downloaded(monkeypatch) -> None:
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    model = MagicMock()
    cross_encoder = MagicMock(side_effect=[OSError("not in cache"), model])
    with (
        patch("sentence_transformers.CrossEncoder", cross_encoder),
        patch("huggingface_hub.hf_hub_download", side_effect=OSError("no int8 file")),
    ):
        assert LocalReranker(threads=1)._load(CPU_RERANKER_MODEL) is model
    assert cross_encoder.call_count == 2
    assert "local_files_only" not in cross_encoder.call_args.kwargs

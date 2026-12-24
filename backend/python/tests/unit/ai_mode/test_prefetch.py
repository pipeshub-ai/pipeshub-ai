"""The Private-mode model set: what is pinned, what the fetch downloads, what the check reports, and the fix it names."""

from __future__ import annotations

import json
import os
import subprocess
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, patch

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


REAL_OCR_GAPS = prefetch.ocr_gaps


@pytest.fixture(autouse=True)
def ocr_models(monkeypatch) -> list[str]:
    """The OCR model files ``ocr_gaps`` reports missing: none unless a test says otherwise."""
    gaps: list[str] = []
    monkeypatch.setattr(prefetch, "ocr_gaps", lambda: list(gaps))
    return gaps


def _clear_artifacts_path(monkeypatch) -> None:
    """Drop ``DOCLING_ARTIFACTS_PATH`` under every casing: Docling's settings loader (and ``operator_artifacts_path``)
    match the name case-insensitively, so a host's ``docling_artifacts_path`` would count too."""
    for key in [k for k in os.environ if k.upper() == "DOCLING_ARTIFACTS_PATH"]:
        monkeypatch.delenv(key)


@pytest.fixture(autouse=True)
def no_host_docling_models(monkeypatch) -> None:
    """Docling's models come from the cache unless a test bakes them: the host's own bake or artifacts path must not
    change what ``missing`` reports."""
    monkeypatch.setenv("PIPESHUB_DOCLING_MODELS_DIR", "off")
    _clear_artifacts_path(monkeypatch)


@pytest.fixture(autouse=True)
def saved_settings(monkeypatch) -> dict:
    """The install's saved AI model settings as the prefetch reads them; bge-m3 saved unless a test says otherwise."""
    box = {"settings": SAVED_BGE_M3}
    monkeypatch.delenv(prefetch.NEW_INSTALL_ENV, raising=False)
    monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)  # cloud: the fallback the tests expect is the cloud one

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


def test_fetch_downloads_the_pinned_revisions_the_int8_reranker_files_and_doclings_models(hub) -> None:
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
    reranker = [c for c in single.call_args_list if c.args[0] == CPU_RERANKER_MODEL]
    assert {c.args[1] for c in reranker} == set(prefetch._RERANKER_INT8)
    assert all(c.kwargs["revision"] == CPU_RERANKER_REVISION for c in reranker)
    # The extra model's snapshot holds no modules.json: asking for it alone records whether the repository has one.
    assert [c.args for c in single.call_args_list if c.args[0] != CPU_RERANKER_MODEL] == [("org/extra", "modules.json")]
    docling.assert_called_once_with()


def test_a_repository_without_modules_json_does_not_fail_the_fetch(hub) -> None:
    from huggingface_hub.errors import EntryNotFoundError

    def single(repo: str, name: str, **_k: object) -> str:
        if name == "modules.json":
            raise EntryNotFoundError("404")
        return "path"

    with (
        patch("huggingface_hub.snapshot_download"),
        patch("huggingface_hub.hf_hub_download", side_effect=single),
        patch("app.modules.parsers.pdf.docling_models.fetch"),
    ):
        prefetch.fetch(("org/plain",))


def _fetch_offline_fakes() -> tuple[Any, Any, Any]:
    return (
        patch("huggingface_hub.snapshot_download"),
        patch("huggingface_hub.hf_hub_download"),
        patch("app.modules.parsers.pdf.docling_models.fetch"),
    )


def _main_ref(hub: Path, repo: str) -> Path:
    return hub / f"models--{repo.replace('/', '--')}" / "refs" / "main"


def test_the_fetch_points_main_at_each_pinned_revision_it_stored(hub) -> None:
    snapshot, single, docling = _fetch_offline_fakes()
    with snapshot, single, docling:
        prefetch.fetch()
    for repo, revision in prefetch.PINNED_REVISIONS.items():
        assert _main_ref(hub, repo).read_text() == revision


def test_cloud_mode_finds_the_fetched_embedder_without_the_hub(hub) -> None:
    """Cloud mode loads ``main``; after a fetch it resolves to the pinned snapshot, as a baked image's does."""
    _cache(hub, PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION, ST_FILES)
    assert prefetch._cached(PRIVATE_MODE_EMBEDDING_MODEL, None, "modules.json") is None
    snapshot, single, docling = _fetch_offline_fakes()
    with snapshot, single, docling:
        prefetch.fetch()
    assert prefetch.pinned_revision(PRIVATE_MODE_EMBEDDING_MODEL) is None
    assert prefetch._cached(PRIVATE_MODE_EMBEDDING_MODEL, None, "modules.json")


def test_the_fetch_keeps_a_main_the_cache_already_has(hub) -> None:
    newer = "b" * 40
    _main_ref(hub, PRIVATE_MODE_EMBEDDING_MODEL).parent.mkdir(parents=True)
    _main_ref(hub, PRIVATE_MODE_EMBEDDING_MODEL).write_text(newer)
    snapshot, single, docling = _fetch_offline_fakes()
    with snapshot, single, docling:
        prefetch.fetch()
    assert _main_ref(hub, PRIVATE_MODE_EMBEDDING_MODEL).read_text() == newer


def test_a_ref_write_cut_short_leaves_no_main_and_the_next_fetch_writes_it(hub, monkeypatch) -> None:
    """An empty or half-written ``main`` would pass the next fetch's "already there" check and never be repaired."""
    from pathlib import Path as RealPath

    write = RealPath.write_text

    def cut_short(self: RealPath, data: str, *a: object, **k: object) -> int:
        self.touch()
        raise OSError("no space left on device")

    snapshot, single, docling = _fetch_offline_fakes()
    with snapshot, single, docling:
        with monkeypatch.context() as patched:
            patched.setattr(RealPath, "write_text", cut_short)
            with pytest.raises(OSError, match="no space"):
                prefetch.fetch()
        ref = _main_ref(hub, PRIVATE_MODE_EMBEDDING_MODEL)
        assert list(ref.parent.iterdir()) == []
        monkeypatch.setattr(RealPath, "write_text", write)
        prefetch.fetch()
    assert ref.read_text() == PRIVATE_MODE_EMBEDDING_REVISION
    assert [p.name for p in ref.parent.iterdir()] == ["main"]


def test_a_main_published_between_the_check_and_the_write_is_kept(hub, monkeypatch) -> None:
    """A hub download into the same cache can publish ``main`` after the fetch saw none: the fetch must not replace it."""
    from pathlib import Path as RealPath

    newer = "b" * 40
    write = RealPath.write_text

    def published_meanwhile(self: RealPath, data: str, *a: object, **k: object) -> int:
        self.with_name("main").write_bytes(newer.encode())
        return write(self, data, *a, **k)

    monkeypatch.setattr(RealPath, "write_text", published_meanwhile)
    snapshot, single, docling = _fetch_offline_fakes()
    with snapshot, single, docling:
        prefetch.fetch()
    ref = _main_ref(hub, PRIVATE_MODE_EMBEDDING_MODEL)
    assert ref.read_text() == newer
    assert [p.name for p in ref.parent.iterdir()] == ["main"]


def test_each_ref_write_uses_a_file_name_of_its_own(hub, monkeypatch) -> None:
    """Two fetches into one cache (two containers, the same process id in each) must not write the same aside file: the
    second would truncate the one the first already linked as ``main``."""
    from pathlib import Path as RealPath

    names: list[str] = []
    write = RealPath.write_text

    def recorded(self: RealPath, data: str, *a: object, **k: object) -> int:
        names.append(self.name)
        return write(self, data, *a, **k)

    monkeypatch.setattr(RealPath, "write_text", recorded)
    snapshot, single, docling = _fetch_offline_fakes()
    with snapshot, single, docling:
        prefetch.fetch()
        _main_ref(hub, PRIVATE_MODE_EMBEDDING_MODEL).unlink()
        prefetch.fetch()
    assert len(names) >= 2
    assert len(set(names)) == len(names)


# A sentence-transformers snapshot as the hub serves it: the transformer at the root, then pooling and normalize.
_MODULES = json.dumps([
    {"path": "", "type": "sentence_transformers.models.Transformer"},
    {"path": "1_Pooling", "type": "sentence_transformers.models.Pooling"},
    {"path": "2_Normalize", "type": "sentence_transformers.models.Normalize"},
])
ST_FILES = (*prefetch._REQUIRED, "config.json", "model.safetensors", "tokenizer.json", "1_Pooling/config.json")


def _cache(root: Path, repo: str, revision: str, files: tuple[str, ...], ref: str | None = None) -> None:
    folder = root / f"models--{repo.replace('/', '--')}"
    snapshot = folder / "snapshots" / revision
    for name in files:
        (snapshot / name).parent.mkdir(parents=True, exist_ok=True)
        (snapshot / name).write_text(_MODULES if name == "modules.json" else "{}")
    if ref:
        (folder / "refs").mkdir(exist_ok=True)
        (folder / "refs" / ref).write_text(revision)


@pytest.fixture
def hub(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr("huggingface_hub.constants.HF_HUB_CACHE", str(tmp_path))
    monkeypatch.setattr("huggingface_hub.file_download.constants.HF_HUB_CACHE", str(tmp_path))
    return tmp_path


def _fill(hub: Path) -> None:
    _cache(hub, PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION, ST_FILES)
    _cache(hub, CPU_RERANKER_MODEL, CPU_RERANKER_REVISION, ST_FILES + prefetch._RERANKER_INT8)
    for repo, (ref, files) in prefetch.DOCLING_FILES.items():
        _cache(hub, repo, "a" * 40, files, ref=ref)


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


def test_cache_holds_a_whole_snapshot_a_local_directory_and_nothing_else(hub, tmp_path) -> None:
    """The embedding server asks this when an offline load fails: only a model that is not held is reported missing."""
    assert not prefetch.cache_holds(PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION)
    _fill(hub)
    assert prefetch.cache_holds(PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION)
    assert not prefetch.cache_holds(PRIVATE_MODE_EMBEDDING_MODEL, "0" * 40)
    assert not prefetch.cache_holds("org/other", None)
    (_snapshot_dir(hub, PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION) / "model.safetensors").unlink()
    assert not prefetch.cache_holds(PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION)
    # A model given as a directory is not fetched from the hub; a name the cache cannot look up is not held.
    local = tmp_path / "local-model"
    local.mkdir()
    assert prefetch.cache_holds(str(local), None)
    with patch.object(prefetch, "_whole", side_effect=ValueError("not a repository name")):
        assert not prefetch.cache_holds("not a repository name", None)


def test_cache_holds_a_bare_name_cached_under_the_sentence_transformers_organisation(hub) -> None:
    """sentence-transformers loads a name without an organisation from ``sentence-transformers/<name>``: a failed
    offline load of a model cached there is not a missing model."""
    assert not prefetch.cache_holds("all-MiniLM-L6-v2", None)
    _cache(hub, "sentence-transformers/all-MiniLM-L6-v2", "b" * 40, ST_FILES, ref="main")
    assert prefetch.cache_holds("all-MiniLM-L6-v2", None)
    assert prefetch.cache_holds("sentence-transformers/all-MiniLM-L6-v2", None)
    # Only a bare name: one with an organisation is looked up as given.
    assert not prefetch.cache_holds("org/all-MiniLM-L6-v2", None)


@pytest.mark.parametrize("broken", ["{not json", '{"a": 1}', "[1]"])
def test_cache_holds_a_snapshot_whose_modules_json_is_broken_though_the_check_names_it_missing(hub, broken) -> None:
    """The file is there, so fetching would not help: the offline loader keeps the load's own error. The installer's
    check (``missing``) still names the model, as it would not load."""
    _fill(hub)
    snapshot = _snapshot_dir(hub, PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION)
    (snapshot / "modules.json").write_text(broken)
    assert prefetch.cache_holds(PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION)
    assert prefetch.missing() == [PRIVATE_MODE_EMBEDDING_MODEL]
    # An absent modules.json is still a model that is not held.
    (snapshot / "modules.json").unlink()
    assert not prefetch.cache_holds(PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION)


def test_another_revision_in_the_cache_does_not_count(hub) -> None:
    _fill(hub)
    _cache(hub, PRIVATE_MODE_EMBEDDING_MODEL, "0" * 40, ST_FILES)
    import shutil

    shutil.rmtree(hub / f"models--{PRIVATE_MODE_EMBEDDING_MODEL.replace('/', '--')}" / "snapshots"
                  / PRIVATE_MODE_EMBEDDING_REVISION)
    assert prefetch.missing() == [PRIVATE_MODE_EMBEDDING_MODEL]


def _snapshot_dir(hub: Path, repo: str, revision: str) -> Path:
    return hub / f"models--{repo.replace('/', '--')}" / "snapshots" / revision


@pytest.mark.parametrize("gone", ["model.safetensors", "tokenizer.json", "1_Pooling/config.json"])
def test_a_snapshot_cut_short_is_missing_though_its_metadata_is_there(hub, gone) -> None:
    """An interrupted download keeps the small files it finished first: the weights, the tokenizer and each module's
    files are what the offline load needs."""
    _fill(hub)
    (_snapshot_dir(hub, PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION) / gone).unlink()
    assert prefetch.missing() == [PRIVATE_MODE_EMBEDDING_MODEL]


def test_the_rerankers_dense_and_layer_norm_modules_need_their_weights(hub) -> None:
    _fill(hub)
    snapshot = _snapshot_dir(hub, CPU_RERANKER_MODEL, CPU_RERANKER_REVISION)
    (snapshot / "modules.json").write_text(json.dumps([
        {"path": "", "type": "sentence_transformers.base.modules.transformer.Transformer"},
        {"path": "2_Dense", "type": "sentence_transformers.base.modules.dense.Dense"},
        {"path": "3_LayerNorm", "type": "sentence_transformers.sentence_transformer.modules.layer_norm.LayerNorm"},
    ]))
    for name in ("2_Dense/config.json", "2_Dense/model.safetensors", "3_LayerNorm/config.json"):
        (snapshot / name).parent.mkdir(exist_ok=True)
        (snapshot / name).write_text("{}")
    assert prefetch.missing() == [CPU_RERANKER_MODEL]
    (snapshot / "3_LayerNorm" / "model.safetensors").write_text("{}")
    assert prefetch.missing() == []


@pytest.mark.parametrize("gone", [None, "0_WordEmbeddings/pytorch_model.bin",
                                  "0_WordEmbeddings/whitespacetokenizer_config.json", "1_Pooling/config.json"])
def test_a_word_embedding_model_is_checked_in_its_module_folders(hub, gone) -> None:
    """Its modules.json names no module at the root, so the root holds no config or tokenizer (as the hub serves
    sentence-transformers/average_word_embeddings_glove.6B.300d)."""
    _fill(hub)
    files = ("modules.json", "0_WordEmbeddings/wordembedding_config.json", "0_WordEmbeddings/pytorch_model.bin",
             "0_WordEmbeddings/whitespacetokenizer_config.json", "1_Pooling/config.json")
    _cache(hub, "org/glove", "d" * 40, files, ref="main")
    snapshot = _snapshot_dir(hub, "org/glove", "d" * 40)
    (snapshot / "modules.json").write_text(json.dumps([
        {"idx": 0, "name": "0", "path": "0_WordEmbeddings", "type": "sentence_transformers.models.WordEmbeddings"},
        {"idx": 1, "name": "1", "path": "1_Pooling", "type": "sentence_transformers.models.Pooling"},
    ]))
    if gone:
        (snapshot / gone).unlink()
    assert prefetch.missing("org/glove") == ([] if gone is None else ["org/glove"])


def test_a_sharded_checkpoint_needs_every_shard(hub) -> None:
    _fill(hub)
    snapshot = _snapshot_dir(hub, PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION)
    (snapshot / "model.safetensors").unlink()
    shards = {"a": "model-00001-of-00002.safetensors", "b": "model-00002-of-00002.safetensors"}
    (snapshot / "model.safetensors.index.json").write_text(json.dumps({"weight_map": shards}))
    (snapshot / shards["a"]).write_text("{}")
    assert prefetch.missing() == [PRIVATE_MODE_EMBEDDING_MODEL]
    (snapshot / shards["b"]).write_text("{}")
    assert prefetch.missing() == []


PLAIN_FILES = ("config.json", "model.safetensors", "tokenizer.json")


def _plain(hub: Path, files: tuple[str, ...] = PLAIN_FILES, *, no_modules_json: bool = True) -> Path:
    """A plain Transformers checkpoint at main, and the cache's record that the repository has no modules.json."""
    _cache(hub, "org/plain", "c" * 40, files, ref="main")
    if no_modules_json:
        marker = hub / "models--org--plain" / ".no_exist" / ("c" * 40) / "modules.json"
        marker.parent.mkdir(parents=True)
        marker.touch()
    return _snapshot_dir(hub, "org/plain", "c" * 40)


def test_a_plain_transformers_checkpoint_loads_without_modules_json(hub) -> None:
    """sentence-transformers builds a Transformer and pooling from config, weights and tokenizer when the repository
    has no modules.json (SentenceTransformer._load_default_modules)."""
    _fill(hub)
    _plain(hub)
    assert prefetch.missing("org/plain") == []


@pytest.mark.parametrize("gone", PLAIN_FILES)
def test_a_plain_checkpoint_cut_short_is_missing(hub, gone) -> None:
    _fill(hub)
    (_plain(hub) / gone).unlink()
    assert prefetch.missing("org/plain") == ["org/plain"]


def test_a_plain_checkpoint_needs_every_shard(hub) -> None:
    _fill(hub)
    snapshot = _plain(hub, ("config.json", "tokenizer.json"))
    (snapshot / "model.safetensors.index.json").write_text(json.dumps({"weight_map": {"a": "model-1.safetensors"}}))
    assert prefetch.missing("org/plain") == ["org/plain"]
    (snapshot / "model-1.safetensors").write_text("{}")
    assert prefetch.missing("org/plain") == []


def test_a_snapshot_without_modules_json_is_missing_unless_the_repository_has_none(hub) -> None:
    """A download cut short before its modules.json would load with the wrong pooling: only a recorded absence counts."""
    _fill(hub)
    _plain(hub, no_modules_json=False)
    assert prefetch.missing("org/plain") == ["org/plain"]


def test_an_unreadable_modules_file_is_missing(hub) -> None:
    _fill(hub)
    (_snapshot_dir(hub, PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION) / "modules.json").write_text("{")
    assert prefetch.missing() == [PRIVATE_MODE_EMBEDDING_MODEL]


@pytest.mark.parametrize("repo", list(prefetch.DOCLING_FILES))
def test_a_docling_repository_without_its_model_files_is_missing(hub, repo) -> None:
    """A folder an interrupted download left, or files at a revision Docling does not ask for, do not count."""
    _fill(hub)
    ref, files = prefetch.DOCLING_FILES[repo]
    (_snapshot_dir(hub, repo, "a" * 40) / files[-1]).unlink()
    assert prefetch.missing() == [repo]
    (hub / f"models--{repo.replace('/', '--')}" / "refs" / ref).unlink()
    _cache(hub, repo, "b" * 40, files, ref="other")
    assert prefetch.missing() == [repo]


def test_the_docling_files_checked_are_the_ones_the_installed_docling_loads() -> None:
    from docling.datamodel.pipeline_options import ThreadedPdfPipelineOptions
    from docling.models.stages.table_structure.table_structure_model import (
        TableStructureModel,
    )

    layout = ThreadedPdfPipelineOptions().layout_options.model_spec
    assert prefetch.DOCLING_FILES[layout.repo_id][0] == layout.revision
    with patch("docling.models.stages.table_structure.table_structure_model.download_hf_model") as download:
        TableStructureModel.download_models()
    assert prefetch.DOCLING_FILES[download.call_args.kwargs["repo_id"]][0] == download.call_args.kwargs["revision"]
    assert set(prefetch.DOCLING_REPOS) == {layout.repo_id, download.call_args.kwargs["repo_id"]}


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
        ({"embedding": [{"provider": "default", "isDefault": True}]}, DEFAULT_EMBEDDING_MODEL),
        ({"embedding": [{"provider": "sentenceTransformers", "configuration": {"model": "org/st"}}]}, "org/st"),
        ({"embedding": [{"provider": "openAI", "isDefault": True, "configuration": {"model": "x"}}]}, None),
        ({"embedding": [{"provider": "default", "configuration": {"model": " BAAI/bge-m3 "}}]}, PRIVATE_MODE_EMBEDDING_MODEL),
        ({"embedding": [{"provider": "huggingFace", "configuration": {"model": "org/a,org/b"}}]}, "org/a"),
    ],
    ids=["saved-bge-m3", "none-saved", "empty", "entry-without-model", "sentence-transformers", "hosted",
         "padded-name", "legacy-comma-list"],
)
def test_the_embedder_covered_is_the_one_the_app_resolves(saved_settings, settings, used) -> None:
    """The prefetch follows the app's own rule: the saved entry, else the fallback the app embeds with when none is
    saved."""
    saved_settings["settings"] = settings
    assert prefetch.embedder() == used


@pytest.mark.parametrize("declared", ["true", None], ids=["new-install", "no-stack-ci-or-image-build"])
def test_settings_that_cannot_be_read_count_as_none_saved_where_no_store_is_expected(
    declared: str | None, saved_settings, monkeypatch
) -> None:
    saved_settings["settings"] = TimeoutError("no store")
    if declared is not None:
        monkeypatch.setenv(prefetch.NEW_INSTALL_ENV, declared)
    assert prefetch.embedder() == DEFAULT_EMBEDDING_MODEL


def test_the_ci_and_image_build_download_needs_no_settings_store(saved_settings, monkeypatch) -> None:
    """The workflow's `python -m app.ai_mode.prefetch`, with no stack and nothing declared, downloads and exits 0."""
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    saved_settings["settings"] = TimeoutError("no store in CI")
    with patch.object(prefetch, "fetch"), patch.object(prefetch, "missing", return_value=[]):
        assert prefetch.main([]) == 0


def test_an_existing_install_needs_its_settings(saved_settings, monkeypatch) -> None:
    monkeypatch.setenv(prefetch.NEW_INSTALL_ENV, "false")
    saved_settings["settings"] = TimeoutError("store stopped")
    with pytest.raises(prefetch.UnresolvedSettings):
        prefetch.embedder()


def test_an_existing_install_whose_settings_cannot_be_read_is_not_certified(
    hub, saved_settings, capsys, monkeypatch
) -> None:
    """Its saved embedder is unknown: the check covers the rest and exits 2, never 0, and a gap still exits 1."""
    monkeypatch.setenv(prefetch.NEW_INSTALL_ENV, "false")
    _fill(hub)
    saved_settings["settings"] = TimeoutError("store stopped")
    assert prefetch.main(["--check"]) == prefetch.UNRESOLVED_EXIT
    err = capsys.readouterr().err
    assert "was not checked" in err and DEFAULT_EMBEDDING_MODEL not in err
    (_snapshot_dir(hub, PRIVATE_MODE_EMBEDDING_MODEL, PRIVATE_MODE_EMBEDDING_REVISION) / "tokenizer.json").unlink()
    assert prefetch.main(["--check"]) == 1


def test_the_fetch_on_unreadable_settings_fetches_the_rest_and_certifies_nothing(saved_settings, monkeypatch) -> None:
    monkeypatch.setenv(prefetch.NEW_INSTALL_ENV, "false")
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    saved_settings["settings"] = TimeoutError("store stopped")
    with patch.object(prefetch, "fetch") as fetch, patch.object(prefetch, "missing", return_value=[]) as check:
        assert prefetch.main([]) == prefetch.UNRESOLVED_EXIT
    fetch.assert_called_once_with(())
    check.assert_called_once_with(None)


def test_with_no_embedding_model_saved_the_check_needs_the_fallback_the_app_loads(hub, saved_settings, capsys) -> None:
    _fill(hub)
    saved_settings["settings"] = {}

    assert prefetch.main(["--check"]) == 1
    assert DEFAULT_EMBEDDING_MODEL in capsys.readouterr().err
    _cache(hub, DEFAULT_EMBEDDING_MODEL, "f" * 40, ST_FILES, ref="main")
    assert prefetch.main(["--check"]) == 0


def test_with_no_embedding_model_saved_the_fetch_downloads_the_fallback_too(saved_settings, monkeypatch) -> None:
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    monkeypatch.setenv(prefetch.NEW_INSTALL_ENV, "true")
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
    monkeypatch.setenv(prefetch.NEW_INSTALL_ENV, "true")
    monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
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
    monkeypatch.setenv(prefetch.NEW_INSTALL_ENV, "true")
    monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)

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
    assert err.count("INFO no AI model settings can be read") == 1
    assert "ERROR" not in err and "Failed to get config" not in err


def test_the_logged_fetch_command_is_not_held_offline_by_the_containers_settings() -> None:
    """The command the app tells an operator to run inside its container, where the hub clients are offline."""
    import subprocess

    command = prefetch.PREFETCH_COMMAND.replace(
        "python -m app.ai_mode.prefetch", """sh -c 'echo "[$HF_HUB_OFFLINE|$TRANSFORMERS_OFFLINE]"'"""
    )
    command = command.replace("cd /app/python && ", "")
    env = {"PATH": "/usr/bin:/bin", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    assert subprocess.run(["sh", "-c", command], env=env, capture_output=True, text=True, check=True).stdout == "[|]\n"


def test_the_check_fails_and_names_the_fix_for_a_missing_or_altered_ocr_model(hub, ocr_models, capsys) -> None:
    _fill(hub)
    ocr_models.append("crnn_mobilenet_v3_small-bded4d49.onnx")

    assert prefetch.main(["--check"]) == 1
    err = capsys.readouterr().err
    assert "crnn_mobilenet_v3_small-bded4d49.onnx" in err and "app.modules.ocr.models fetch" in err


def test_the_fetch_fetches_missing_ocr_models_into_the_ocr_folder(hub, ocr_models, monkeypatch) -> None:
    ocr_models.append("crnn_mobilenet_v3_small-bded4d49.onnx")
    fetched: list[object] = []

    def fetch_ocr(directory: object) -> list[object]:
        fetched.append(directory)
        ocr_models.clear()
        return []

    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.setenv("OCR_MODEL_DIR", str(hub / "ocr"))
    monkeypatch.setattr("app.modules.ocr.models.fetch", fetch_ocr)
    monkeypatch.setattr(prefetch, "fetch", lambda extra: _fill(hub))

    assert prefetch.main([]) == 0
    assert [str(d) for d in fetched] == [str(hub / "ocr")]


def test_without_ocr_model_dir_the_fetch_writes_under_the_user_s_cache_root(hub, tmp_path, monkeypatch) -> None:
    """The CPU models CI job runs the prefetch as a user who is not root, with no OCR_MODEL_DIR: the OCR models go
    to that user's cache root (XDG_CACHE_HOME, else ~/.cache), never to /root, and the app looks there too."""
    from app.modules.ocr import models

    monkeypatch.setattr(prefetch, "ocr_gaps", REAL_OCR_GAPS)
    monkeypatch.delenv("OCR_MODEL_DIR", raising=False)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(prefetch, "fetch", lambda extra: _fill(hub))
    written: list[Path] = []

    def fetch_ocr(directory: Path) -> list[Path]:
        directory.mkdir(parents=True)  # as the real fetch does: fails where the user cannot write
        for model in models.SHIPPED:
            (directory / model.name).write_bytes(b"x")
            written.append(directory / model.name)
        return written

    def checked_path(model: models.ModelFile, directory: Path | None = None) -> Path:
        path = (directory or models.model_dir()) / model.name
        if not path.is_file():
            raise models.ModelUnavailable(model.name)
        return path

    monkeypatch.setattr(models, "fetch", fetch_ocr)
    monkeypatch.setattr(models, "checked_path", checked_path)

    assert models.model_dir() == tmp_path / "cache" / "pipeshub-ocr"
    assert prefetch.main([]) == 0
    assert written and all(path.parent == tmp_path / "cache" / "pipeshub-ocr" for path in written)
    monkeypatch.delenv("XDG_CACHE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert models.model_dir() == tmp_path / "home" / ".cache" / "pipeshub-ocr"


@pytest.mark.parametrize("args", [[], ["--check"]], ids=["fetch", "check"])
def test_a_host_without_tesseract_or_its_hindi_model_passes(hub, monkeypatch, capsys, args) -> None:
    """The CPU models CI job runs the prefetch where Tesseract is not installed: the Hindi model is the image's to
    provide and is checked with the image, not by the prefetch, which owns only what it can fetch."""
    from app.modules.ocr import models

    monkeypatch.setattr(prefetch, "ocr_gaps", REAL_OCR_GAPS)
    monkeypatch.setattr(models, "SHIPPED", ())  # OnnxTR's files present: only Tesseract is missing here
    monkeypatch.setattr(models.shutil, "which", lambda name: None)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.setattr(prefetch, "fetch", lambda extra: _fill(hub))
    _fill(hub)

    assert prefetch.main(args) == 0, capsys.readouterr().err


def test_ocr_gaps_checks_every_pinned_ocr_model_by_its_hash(tmp_path, monkeypatch) -> None:
    """The real check, not the fixture: OnnxTR's files by hash in OCR_MODEL_DIR; never Tesseract's Hindi model."""
    import hashlib

    from app.modules.ocr import models

    monkeypatch.undo()
    monkeypatch.setenv("OCR_MODEL_DIR", str(tmp_path))
    monkeypatch.setattr(models, "hindi_problem", lambda: "missing")
    assert set(prefetch.ocr_gaps()) == {m.name for m in models.SHIPPED}

    good = models.ModelFile("m.onnx", "https://example.invalid/m.onnx", hashlib.sha256(b"m").hexdigest())
    (tmp_path / "m.onnx").write_bytes(b"m")
    (tmp_path / "bad.onnx").write_bytes(b"x")
    monkeypatch.setattr(models, "SHIPPED", (good, models.ModelFile("bad.onnx", "https://example.invalid/b", "0" * 64)))
    assert prefetch.ocr_gaps() == ["bad.onnx"]


def _bake_docling(root: Path) -> None:
    """A models directory as the image bakes it: every pinned file at its pinned size."""
    from app.modules.parsers.pdf import docling_models

    for model in docling_models.DOCLING_PDF_MODELS:
        for name, pin in model.files.items():
            path = root / model.folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb") as handle:
                handle.truncate(pin.size)


@pytest.fixture
def baked(tmp_path, monkeypatch) -> Path:
    from app.modules.parsers.pdf import docling_models, docling_processor

    root = tmp_path / "baked"
    root.mkdir()
    # The image's own path, as in a container: a directory the operator names is also hashed, which fake files fail.
    monkeypatch.setattr(docling_models, "DEFAULT_DIR", str(root))
    monkeypatch.delenv(docling_models.MODELS_DIR_ENV, raising=False)
    _clear_artifacts_path(monkeypatch)
    monkeypatch.setattr(docling_processor, "_baked_disabled", False)
    return root


def test_docling_models_baked_into_the_image_are_not_missing_offline(hub, baked, monkeypatch) -> None:
    """The image carries both models; with the hub offline and an empty cache they are what the parser loads."""
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    _fill(hub)
    import shutil

    for repo in prefetch.DOCLING_REPOS:
        shutil.rmtree(hub / f"models--{repo.replace('/', '--')}")
    _bake_docling(baked)
    assert prefetch.missing() == []


def test_docling_models_are_missing_when_neither_the_image_nor_the_cache_has_them(hub, baked, monkeypatch) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    _fill(hub)
    import shutil

    for repo in prefetch.DOCLING_REPOS:
        shutil.rmtree(hub / f"models--{repo.replace('/', '--')}")
    assert prefetch.missing() == list(prefetch.DOCLING_REPOS)


def test_docling_models_in_the_cache_only_are_not_missing(hub, baked) -> None:
    _fill(hub)  # a bare image directory, the cache full
    assert prefetch.missing() == []


def test_an_incomplete_baked_directory_falls_back_to_the_cache_as_the_parser_does(hub, baked) -> None:
    _fill(hub)
    _bake_docling(baked)
    (baked / "docling-project--docling-layout-heron" / "model.safetensors").unlink()  # a file the active mode requires
    import shutil

    shutil.rmtree(hub / "models--docling-project--docling-layout-heron")
    assert prefetch.missing() == ["docling-project/docling-layout-heron"]


def test_an_operators_artifacts_path_that_lacks_the_models_is_missing_whatever_the_cache_holds(hub, baked, monkeypatch) -> None:
    """Docling reads that directory and nothing else, so a full cache does not help."""
    _fill(hub)
    monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", str(baked))  # empty
    assert prefetch.missing() == list(prefetch.DOCLING_REPOS)


def test_an_operators_artifacts_path_that_is_partial_or_absent_is_missing(hub, baked, monkeypatch) -> None:
    monkeypatch.setenv("PDF_DOCLING_TABLE_MODE", "accurate")  # the file removed below is the accurate mode's: pin the mode
    _fill(hub)
    _bake_docling(baked)
    (baked / "docling-project--docling-models" / "model_artifacts" / "tableformer" / "accurate"
     / "tableformer_accurate.safetensors").unlink()
    monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", str(baked))
    assert prefetch.missing() == list(prefetch.DOCLING_REPOS)
    monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", str(baked / "nowhere"))
    assert prefetch.missing() == list(prefetch.DOCLING_REPOS)


def test_an_operators_artifacts_path_that_holds_the_models_is_not_missing(hub, baked, monkeypatch) -> None:
    _bake_docling(baked)
    monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", str(baked))
    assert not [r for r in prefetch.missing() if r in prefetch.DOCLING_REPOS]  # the cache is empty: only the path counts


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads a file whatever its mode")
def test_a_models_directory_whose_weights_cannot_be_read_does_not_count(hub, baked, monkeypatch) -> None:
    """Its files can be listed and have their pinned sizes, but the loader could not open them."""
    monkeypatch.setenv("PDF_DOCLING_TABLE_MODE", "accurate")
    _bake_docling(baked)
    (baked / "docling-project--docling-layout-heron" / "model.safetensors").chmod(0)
    assert [r for r in prefetch.missing() if r in prefetch.DOCLING_REPOS] == list(prefetch.DOCLING_REPOS)  # the cache is empty too
    monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", str(baked))
    assert [r for r in prefetch.missing() if r in prefetch.DOCLING_REPOS] == list(prefetch.DOCLING_REPOS)


def test_the_check_names_the_operators_directory_and_its_remedy_when_that_directory_lacks_the_models(
    hub, baked, monkeypatch, capsys
) -> None:
    """With DOCLING_ARTIFACTS_PATH set Docling reads that directory only and the fill command refuses to run, so
    the check must not send the operator to the cache."""
    _fill(hub)
    monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", str(baked))  # empty

    assert prefetch.main(["--check"]) == 1
    err = capsys.readouterr().err
    for repo in prefetch.DOCLING_REPOS:
        assert repo in err
    assert str(baked) in err and "DOCLING_ARTIFACTS_PATH" in err and "or unset it" in err
    assert prefetch.PREFETCH_COMMAND not in err and "is not in the model cache" not in err


def test_the_check_still_names_the_fill_command_when_no_artifacts_path_is_set(hub, baked, monkeypatch, capsys) -> None:
    import shutil

    _fill(hub)
    for repo in prefetch.DOCLING_REPOS:
        shutil.rmtree(hub / f"models--{repo.replace('/', '--')}")
    assert prefetch.main(["--check"]) == 1
    assert prefetch.PREFETCH_COMMAND in capsys.readouterr().err


def test_a_fill_that_left_doclings_models_out_of_the_cache_says_so(hub, baked, monkeypatch, capsys) -> None:
    """With DOCLING_ARTIFACTS_PATH set, Docling builds its pipeline from that directory and downloads nothing. The fill
    passes for this environment, but a copy of the cache it wrote would lack Docling: the fill names that."""
    import shutil

    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    _fill(hub)
    for repo in prefetch.DOCLING_REPOS:
        shutil.rmtree(hub / f"models--{repo.replace('/', '--')}")
    _bake_docling(baked)
    monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", str(baked))
    with patch.object(prefetch, "fetch"):
        assert prefetch.main([]) == 0
    err = capsys.readouterr().err
    assert "not put in the model cache" in err and str(baked) in err and "unset it" in err
    _clear_artifacts_path(monkeypatch)
    _fill(hub)
    with patch.object(prefetch, "fetch"):
        assert prefetch.main([]) == 0
    assert "not put in the model cache" not in capsys.readouterr().err


@pytest.mark.parametrize("passes", [True, False])
def test_the_check_of_a_named_models_directory_leaves_the_converter_to_hash_it_again(hub, tmp_path, monkeypatch, passes) -> None:
    """The check hashes a directory the operator named, and keeps no verdict: the converter hashes what it loads, and
    a directory repaired after a failed check is taken."""
    from app.modules.parsers.pdf import docling_models, docling_processor

    named = tmp_path / "named"
    _bake_docling(named)
    _fill(hub)
    monkeypatch.setenv(docling_models.MODELS_DIR_ENV, str(named))
    monkeypatch.setattr(docling_processor, "_baked_disabled", False)
    monkeypatch.setattr(docling_processor, "_baked_verified", {})
    verify = MagicMock(return_value=[] if passes else ["a file does not match its hash"])
    monkeypatch.setattr(docling_models, "verify", verify)
    assert prefetch.missing() == []  # served from the directory, or from the full cache when it fails
    verify.assert_called_once()
    assert docling_processor._baked_verified == {}
    verify.return_value = []
    assert docling_processor._baked_choice(docling_processor._table_mode_name())[1] == "image"
    assert verify.call_count == 2  # the converter hashed it itself
    assert docling_processor._baked_verified == {str(named): True}


def _drop_docling_from_cache(hub: Path) -> None:
    import shutil

    for repo in prefetch.DOCLING_REPOS:
        shutil.rmtree(hub / f"models--{repo.replace('/', '--')}")


def _load_in_process(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
    """``subprocess.run`` for the load child, run here: the real ``docling_models load`` on the directory it names."""
    from app.modules.parsers.pdf import docling_models

    assert cmd[1:4] == ["-m", "app.modules.parsers.pdf.docling_models", "load"]
    assert kwargs["timeout"] == prefetch.DOCLING_LOAD_TIMEOUT_SECONDS
    env = cast("dict[str, str]", kwargs["env"])
    assert env["HF_HUB_OFFLINE"] == "1" and env["TRANSFORMERS_OFFLINE"] == "1"
    return subprocess.CompletedProcess(cmd, docling_models.main(cmd[3:]), b"", b"")


@pytest.mark.timeout(300)  # a real load of the PDF models
def test_a_damaged_image_directory_fails_the_check_and_names_it(hub, baked, monkeypatch, capsys) -> None:
    """Every file at its pinned size, so the size check passes, but none of them loads (a damaged image). Offline,
    with no copy in the cache, the check loads the models once, fails, and names the directory and the fix."""
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    _fill(hub)
    _drop_docling_from_cache(hub)
    _bake_docling(baked)  # zero-filled weights: the right sizes, not loadable
    assert prefetch.missing() == []  # the size check alone passes it
    monkeypatch.setattr(subprocess, "run", _load_in_process)
    assert prefetch.main(["--check"]) == 1
    err = capsys.readouterr().err
    assert f"Docling's PDF models in the image's directory {baked} did not load" in err
    assert "pull the app image again" in err and "PIPESHUB_DOCLING_MODELS_DIR=off" in err


def test_a_damaged_image_directory_with_the_models_in_the_cache_passes_with_a_note(hub, baked, monkeypatch, capsys) -> None:
    """The parser falls back to the cache when the image's directory does not load, so the install still works."""
    _fill(hub)
    _bake_docling(baked)
    calls: list[str | None] = []
    monkeypatch.setattr(prefetch, "_load_docling", lambda directory: calls.append(directory) or (prefetch.DoclingLoad.LOADED if directory is None else prefetch.DoclingLoad.REJECTED), raising=False)
    assert prefetch.main(["--check"]) == 0
    assert "the copy in the model cache (HF_HOME) is used instead" in capsys.readouterr().err
    assert calls == [str(baked), None]  # the cache copy is loaded, not only found


def test_a_damaged_image_directory_and_a_cache_copy_that_does_not_load_fail_the_check(hub, baked, monkeypatch, capsys) -> None:
    """Every cached file is there, but the copy does not load: the parser's run-time fallback would fail too."""
    _fill(hub)
    _bake_docling(baked)
    monkeypatch.setattr(prefetch, "_load_docling", lambda directory: prefetch.DoclingLoad.REJECTED, raising=False)
    assert prefetch.main(["--check"]) == 1
    err = capsys.readouterr().err
    assert "has no copy that loads to use instead" in err and "is used instead" not in err


@pytest.mark.parametrize("outcome", ["TIMED_OUT", "OUT_OF_MEMORY"])
def test_a_load_the_parser_does_not_fall_back_from_fails_the_check_whatever_the_cache_holds(
    hub, baked, monkeypatch, capsys, outcome: str,
) -> None:
    """The parser switches to the cache only when the image's directory fails to load: it raises a lack of memory again
    and waits on a load that does not finish. So a cache copy that loads covers neither, and a fetch cannot help."""
    _fill(hub)
    _bake_docling(baked)
    failed = prefetch.DoclingLoad[outcome]
    monkeypatch.setattr(prefetch, "_load_docling", lambda directory: prefetch.DoclingLoad.LOADED if directory is None else failed, raising=False)
    assert prefetch.main(["--check"]) == prefetch.DOCLING_UNFIXABLE_EXIT
    err = capsys.readouterr().err
    assert "is used instead" not in err and "does not switch to the model cache" in err


def test_an_operators_directory_that_does_not_load_is_not_left_to_a_fetch(hub, baked, monkeypatch) -> None:
    """Docling reads DOCLING_ARTIFACTS_PATH and nothing else: filling the cache cannot change it, so the installer must not
    fetch and then load that directory again with no time limit."""
    _fill(hub)
    _bake_docling(baked)
    monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", str(baked))
    for outcome in (prefetch.DoclingLoad.REJECTED, prefetch.DoclingLoad.TIMED_OUT):
        monkeypatch.setattr(prefetch, "_load_docling", lambda directory, o=outcome: o, raising=False)
        assert prefetch.main(["--check"]) == prefetch.DOCLING_UNFIXABLE_EXIT


@pytest.mark.parametrize(("returncode", "outcome"), [(0, "LOADED"), (1, "REJECTED"), (3, "OUT_OF_MEMORY"), (-9, "OUT_OF_MEMORY")])
def test_the_load_childs_exit_says_how_the_load_ended(monkeypatch, returncode: int, outcome: str) -> None:
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, returncode, b"", b""))
    assert prefetch._load_docling(None) is prefetch.DoclingLoad[outcome]


def test_the_load_child_reports_a_lack_of_memory_apart(monkeypatch) -> None:
    from app.modules.parsers.pdf import docling_models, docling_processor

    class Converter:
        def __init__(self, error: Exception) -> None:
            self.error = error

        def initialize_pipeline(self, _format: object) -> None:
            raise self.error

    for error, code in ((MemoryError(), docling_models.LOAD_OUT_OF_MEMORY_EXIT), (ValueError("bad weights"), 1)):
        monkeypatch.setattr(docling_processor, "_build_converter", lambda choice, e=error: Converter(e))
        assert docling_models.load(None) == code


def test_the_load_child_gets_an_absolute_directory(hub, baked, monkeypatch) -> None:
    """The child starts in backend/python: a relative directory would name another directory there."""
    seen: list[list[str]] = []

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.chdir(baked.parent)
    assert prefetch._load_docling(baked.name) is prefetch.DoclingLoad.LOADED
    assert prefetch._load_docling(None) is prefetch.DoclingLoad.LOADED
    assert seen[0][-1] == str(baked) and seen[1][-1] == "load"


@pytest.mark.parametrize("env", ["DOCLING_ARTIFACTS_PATH", "PIPESHUB_DOCLING_MODELS_DIR"])
def test_a_directory_setting_is_read_as_docling_reads_it(baked, monkeypatch, env: str) -> None:
    """Docling expands `~` (its pipelines call expanduser) and opens a relative path from the working directory:
    the check reads the same directory, as an absolute path every caller and child can use."""
    from app.modules.parsers.pdf import docling_models

    monkeypatch.setenv("HOME", str(baked.parent))
    monkeypatch.setenv(env, f"~/{baked.name}")
    read = docling_models.operator_artifacts_path if env == "DOCLING_ARTIFACTS_PATH" else docling_models.models_dir_setting
    assert read() == str(baked)
    monkeypatch.chdir(baked.parent)
    monkeypatch.setenv(env, baked.name)
    assert read() == str(baked)


def test_a_complete_operator_directory_named_with_a_tilde_is_not_missing(hub, baked, monkeypatch) -> None:
    _fill(hub)
    _drop_docling_from_cache(hub)
    _bake_docling(baked)
    monkeypatch.setenv("HOME", str(baked.parent))
    monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", f"~/{baked.name}")
    assert prefetch.missing() == []


def test_a_damaged_operators_directory_fails_the_check_whatever_the_cache_holds(hub, baked, monkeypatch, capsys) -> None:
    _fill(hub)
    _bake_docling(baked)
    monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", str(baked))
    monkeypatch.setattr(prefetch, "_load_docling", lambda directory: prefetch.DoclingLoad.REJECTED, raising=False)
    assert prefetch.main(["--check"]) == prefetch.DOCLING_UNFIXABLE_EXIT
    err = capsys.readouterr().err
    assert f"Docling's PDF models in {baked} (DOCLING_ARTIFACTS_PATH) did not load" in err
    assert f"fill the directory DOCLING_ARTIFACTS_PATH names ({baked}) or unset it" in err


def test_a_load_that_does_not_finish_fails_the_check_at_the_constant_timeout(hub, baked, monkeypatch, capsys) -> None:
    _fill(hub)
    _drop_docling_from_cache(hub)
    _bake_docling(baked)
    seen: dict = {}

    def hung(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(cmd, cast("float", kwargs["timeout"]))

    monkeypatch.setattr(subprocess, "run", hung)
    assert prefetch.main(["--check"]) == prefetch.DOCLING_UNFIXABLE_EXIT
    assert seen["timeout"] == prefetch.DOCLING_LOAD_TIMEOUT_SECONDS
    assert f"did not load within {prefetch.DOCLING_LOAD_TIMEOUT_SECONDS} seconds" in capsys.readouterr().err


def test_models_that_load_pass_and_the_cache_alone_is_not_loaded(hub, baked, monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(prefetch, "_load_docling", lambda directory: calls.append(directory) or prefetch.DoclingLoad.LOADED, raising=False)
    _fill(hub)
    assert prefetch.main(["--check"]) == 0  # a bare image directory: Docling reads the cache, nothing to load
    assert calls == []
    _bake_docling(baked)
    assert prefetch.main(["--check"]) == 0
    assert calls == [str(baked)]

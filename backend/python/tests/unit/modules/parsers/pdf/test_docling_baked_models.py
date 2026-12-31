"""The Docling PDF models in the image: where the parser finds them, what happens when Docling rejects them, and the
pins and build step in ``docling_models``. The first PDF parse must make no Hugging Face request and no fallback to
another parser may happen without a log line."""
from __future__ import annotations

import errno
import functools
import hashlib
import logging
import threading
import types
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.modules.parsers.pdf import docling_models as dm
from app.modules.parsers.pdf import docling_processor as dp
from app.utils.error_class import classify_error
from tests.support.log_capture import assert_text_free, failure_line

if TYPE_CHECKING:
    import os
    from collections.abc import Callable
    from typing import Any

PINS = dm.DOCLING_PDF_MODELS


@pytest.fixture
def fake_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A directory laid out as the image's, with tiny files; the pins and licence texts are patched to match."""
    new_pins = []
    for pin in PINS:
        files = {}
        for name in pin.files:
            data = f"{pin.folder}/{name}".encode()
            path = tmp_path / pin.folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            files[name] = dm.FilePin(len(data), hashlib.sha256(data).hexdigest())
        new_pins.append(dm.ModelPin(**{**pin.__dict__, "files": files}))
    licences = {}
    (tmp_path / "LICENSES").mkdir()
    for name in dm.LICENCE_TEXTS:
        (tmp_path / "LICENSES" / name).write_bytes(name.encode())
        licences[name] = hashlib.sha256(name.encode()).hexdigest()
    monkeypatch.setattr(dm, "DOCLING_PDF_MODELS", tuple(new_pins))
    monkeypatch.setattr(dm, "LICENCE_TEXTS", licences)
    (tmp_path / "NOTICE").write_text(dm.notice_text())  # what bake writes, for the patched pins
    monkeypatch.setattr(dm, "DEFAULT_DIR", str(tmp_path))
    monkeypatch.setattr(dp.docling_models, "DEFAULT_DIR", str(tmp_path))
    monkeypatch.delenv("DOCLING_ARTIFACTS_PATH", raising=False)
    monkeypatch.delenv(dm.MODELS_DIR_ENV, raising=False)
    monkeypatch.setattr(dp, "_baked_disabled", False)
    monkeypatch.setattr(dp, "_baked_verified", {})
    monkeypatch.setattr(dp, "_converter_choice", None, raising=False)
    return tmp_path


def _heron_file(root: Path, name: str) -> Path:
    return root / PINS[0].folder / name


# -- U1 -----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["accurate", "fast"])
def test_baked_path_complete_dir_is_returned(fake_dir: Path, mode: str) -> None:
    assert dp._baked_artifacts_path(mode) == str(fake_dir)


@pytest.mark.parametrize("name", ["config.json", "preprocessor_config.json", "model.safetensors"])
@pytest.mark.parametrize("damage", ["missing", "size"])
def test_baked_path_heron_file_missing_or_wrong_size(fake_dir: Path, name: str, damage: str) -> None:
    path = _heron_file(fake_dir, name)
    path.unlink() if damage == "missing" else path.write_bytes(path.read_bytes() + b"x")
    assert dp._baked_artifacts_path("accurate") is None
    assert dp._baked_artifacts_path("fast") is None


@pytest.mark.parametrize("mode", ["accurate", "fast"])
@pytest.mark.parametrize("damage", ["missing", "size"])
def test_baked_path_tableformer_file_missing_or_wrong_size(fake_dir: Path, mode: str, damage: str) -> None:
    other = "fast" if mode == "accurate" else "accurate"
    for name in PINS[1].required(mode):
        path = fake_dir / PINS[1].folder / name
        original = path.read_bytes()
        path.unlink() if damage == "missing" else path.write_bytes(original + b"x")
        assert dp._baked_artifacts_path(mode) is None, name
        assert dp._baked_artifacts_path(other) == str(fake_dir), "the other mode does not need these files"
        path.write_bytes(original)


def test_baked_path_fast_needs_only_fast(fake_dir: Path) -> None:
    for name in PINS[1].required("accurate"):
        (fake_dir / PINS[1].folder / name).unlink()
    assert dp._baked_artifacts_path("fast") == str(fake_dir)


def test_baked_path_operator_setting_wins(fake_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", "/models")
    assert dp._baked_artifacts_path("accurate") is None
    assert dp._baked_choice("accurate")[1] == "operator"


def test_baked_path_off_and_empty_values(fake_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(dm.MODELS_DIR_ENV, "off")
    assert dp._baked_artifacts_path("accurate") is None
    assert dp._baked_choice("accurate")[1:] == ("hub", "off")
    monkeypatch.setenv(dm.MODELS_DIR_ENV, "")
    monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", "")
    assert dp._baked_artifacts_path("accurate") == str(fake_dir)


def test_baked_path_disabled_flag_returns_none(fake_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dp, "_baked_disabled", True)
    assert dp._baked_artifacts_path("accurate") is None


# -- U2 -----------------------------------------------------------------------------------------------------------

class _Converter:
    def __init__(self, artifacts: str | None, probe: Callable[[_Converter], None]) -> None:
        self.artifacts, self.probe = artifacts, probe

    def initialize_pipeline(self, fmt: object) -> None:
        self.probe(self)


@pytest.fixture
def converters(fake_dir: Path, monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    state = types.SimpleNamespace(built=[], probes=0, fail=None, lock=threading.Lock())

    def probe(conv: _Converter) -> None:
        with state.lock:
            state.probes += 1
        if state.fail is not None and conv.artifacts is not None:
            raise state.fail

    @functools.lru_cache(maxsize=1)
    def get() -> _Converter:
        conv = _Converter(dp._baked_artifacts_path("accurate"), probe)
        state.built.append(conv)
        return conv

    monkeypatch.setattr(dp, "_get_converter", get)
    monkeypatch.setattr(dp, "_pdf_probe_done", False)
    monkeypatch.setattr(dp, "require_off_loop", lambda: None)
    return state


def test_converter_uses_baked_dir(fake_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class Options:
        def __init__(self, **kwargs: object) -> None:
            seen.update(kwargs)

    import docling.datamodel.pipeline_options as po
    import docling.document_converter as dc

    monkeypatch.setattr(po, "ThreadedPdfPipelineOptions", Options)
    monkeypatch.setattr(dc, "PdfFormatOption", lambda **k: None)
    monkeypatch.setattr(dc, "DocumentConverter", lambda **k: object())
    dp._get_converter.cache_clear()
    try:
        dp._get_converter()
        assert seen["artifacts_path"] == str(fake_dir)
        monkeypatch.setenv(dm.MODELS_DIR_ENV, "off")
        dp._get_converter.cache_clear()
        dp._get_converter()
        assert seen["artifacts_path"] is None
    finally:
        dp._get_converter.cache_clear()


def test_pdf_converter_logs_the_source_once(converters: types.SimpleNamespace, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    first = dp._pdf_converter()
    assert dp._pdf_converter() is first
    events = [r for r in caplog.records if r.getMessage().startswith("docling.models.source")]
    assert [r.getMessage() for r in events] == ["docling.models.source source=image"]
    assert_text_free(caplog.records)
    assert converters.probes == 1


@pytest.mark.parametrize("setting,reason", [("off", "off"), ("/nowhere", "incomplete")])
def test_pdf_converter_hub_source_has_a_reason_and_no_probe(
    converters: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, setting: str, reason: str
) -> None:
    monkeypatch.setenv(dm.MODELS_DIR_ENV, setting)
    caplog.set_level(logging.INFO)
    dp._pdf_converter()
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO] == [
        f"docling.models.source source=hub reason={reason}"
    ]
    assert_text_free(caplog.records)
    assert converters.probes == 0


def test_pdf_converter_operator_source(converters: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("DOCLING_ARTIFACTS_PATH", "/models")
    caplog.set_level(logging.INFO)
    dp._pdf_converter()
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO] == ["docling.models.source source=operator"]
    assert_text_free(caplog.records)
    assert converters.probes == 0


def test_init_failure_falls_back_to_hub_loudly(converters: types.SimpleNamespace, caplog: pytest.LogCaptureFixture) -> None:
    converters.fail = ValueError("layout config mismatch")
    caplog.set_level(logging.INFO)
    conv = dp._pdf_converter()
    assert conv.artifacts is None and dp._baked_disabled is True
    fields = failure_line(
        caplog.records, "docling.models.source source=hub reason=rejected", classify_error(converters.fail), logging.ERROR,
        "layout config mismatch",
    )
    assert fields["error_type"] == "ValueError"
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
        "docling.models.source source=hub reason=rejected"
    ], "one line, no second warning from the handler"
    assert dp._pdf_converter() is conv and converters.probes == 1, "the second call does not probe again"


def test_concurrent_failing_probe_runs_once(converters: types.SimpleNamespace, caplog: pytest.LogCaptureFixture) -> None:
    converters.fail = ValueError("layout config mismatch")
    caplog.set_level(logging.INFO)
    results: list[Any] = []

    def work() -> None:
        results.append(dp._pdf_converter())

    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert converters.probes == 1
    failure_line(caplog.records, "docling.models.source source=hub reason=rejected", classify_error(converters.fail), logging.ERROR, "layout config mismatch")
    assert len(converters.built) == 2, "the first converter and one rebuilt"
    assert {id(r) for r in results} == {id(converters.built[1])}


def test_memory_error_from_probe_propagates(converters: types.SimpleNamespace) -> None:
    converters.fail = MemoryError()
    with pytest.raises(MemoryError):
        dp._pdf_converter()
    assert dp._baked_disabled is False and dp._pdf_probe_done is False
    converters.fail = OSError(errno.ENOMEM, "no memory")
    with pytest.raises(OSError):
        dp._pdf_converter()
    assert dp._baked_disabled is False


def test_converter_for_picks_by_head_or_name(converters: types.SimpleNamespace) -> None:
    pdf = dp._converter_for("x.bin", b"%PDF-1.7")
    assert converters.probes == 1
    assert dp._converter_for("A.PDF", b"") is pdf
    assert dp._converter_for("a.docx", b"PK\x03\x04") is pdf  # the shared converter, no further probe
    assert converters.probes == 1


def test_docx_in_worker_does_not_probe(converters: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    class Result:
        status = types.SimpleNamespace(value="success")
        input = types.SimpleNamespace(_backend=types.SimpleNamespace(unload=lambda: None))
        document = types.SimpleNamespace(model_dump_json=lambda: "{}")

    monkeypatch.setattr(_Converter, "convert", lambda self, *a, **k: Result(), raising=False)
    assert dp._parse_document_in_worker("report.docx", b"PK\x03\x04rest") == "{}"
    assert converters.probes == 0
    assert dp._parse_document_in_worker("report.pdf", b"%PDF-1.4") == "{}"
    assert converters.probes == 1


def test_chat_docx_does_not_load_pdf_models(converters: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect

    from app.modules.parsers import chat_docling

    source = inspect.getsource(chat_docling.docx_to_blocks)
    assert "initialize_pipeline" not in source and "_pdf_converter" not in source
    assert "_get_converter()" in source
    assert converters.probes == 0


def test_get_converter_never_probes() -> None:
    assert "initialize_pipeline" not in __import__("inspect").getsource(dp._get_converter)


# -- U3 -----------------------------------------------------------------------------------------------------------

def test_verify_good_dir_is_clean_and_allows_cards(fake_dir: Path) -> None:
    assert dm.verify(fake_dir) == []
    (fake_dir / PINS[0].folder / "README.md").write_text("card")
    assert dm.verify(fake_dir) == []


def test_verify_reports_each_problem(fake_dir: Path) -> None:
    heron = PINS[0]
    _heron_file(fake_dir, "config.json").unlink()
    _heron_file(fake_dir, "preprocessor_config.json").write_bytes(b"x")
    weights = _heron_file(fake_dir, "model.safetensors")
    weights.write_bytes(b"y" * len(weights.read_bytes()))  # same size, other bytes
    (fake_dir / heron.folder / "extra.bin").write_bytes(b"z")
    (fake_dir / "LICENSES" / "Apache-2.0.txt").write_bytes(b"altered")
    (fake_dir / "LICENSES" / "CDLA-Permissive-2.0.txt").unlink()
    (fake_dir / "NOTICE").unlink()
    problems = "\n".join(dm.verify(fake_dir))
    assert "config.json: missing" in problems
    assert "preprocessor_config.json: size 1" in problems
    assert "model.safetensors: sha256 " in problems and "expected " in problems
    assert "extra.bin: not a pinned file" in problems
    assert "LICENSES/Apache-2.0.txt: sha256" in problems
    assert "LICENSES/CDLA-Permissive-2.0.txt: missing" in problems
    assert "NOTICE: missing" in problems


def test_verify_not_a_directory(tmp_path: Path) -> None:
    assert dm.verify(tmp_path / "nope")


def test_bake_downloads_pins_and_fixes_metadata(fake_dir: Path, tmp_path_factory: pytest.TempPathFactory,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path_factory.mktemp("baked")
    licences = fake_dir / "LICENSES"
    calls: list[dict[str, Any]] = []

    def snapshot_download(**kwargs: object) -> str:
        calls.append(kwargs)
        pin = next(p for p in dm.DOCLING_PDF_MODELS if p.repo_id == kwargs["repo_id"])
        for name in pin.files:
            src = fake_dir / pin.folder / name
            dst = Path(kwargs["local_dir"]) / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        (Path(kwargs["local_dir"]) / ".cache").mkdir()
        return kwargs["local_dir"]

    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "snapshot_download", snapshot_download)
    secret = fake_dir / "token"
    secret.write_text("hf_secret\n")
    monkeypatch.setattr(dm, "TOKEN_FILE", str(secret))
    monkeypatch.setenv("HF_TOKEN", "must-not-be-used")
    dm.bake(target, licences, epoch=123)
    assert [c["revision"] for c in calls] == [p.revision for p in dm.DOCLING_PDF_MODELS]
    assert all(len(c["revision"]) == 40 and set(c["allow_patterns"]) >= set(p.files)
               for c, p in zip(calls, dm.DOCLING_PDF_MODELS, strict=True))
    assert all(c["token"] == "hf_secret" for c in calls)
    assert not list(target.rglob(".cache"))
    assert "NOTICE" in {p.name for p in target.iterdir()}
    assert dm.verify(target) == []
    assert {p.stat().st_mtime for p in target.rglob("*")} == {123}
    assert {p.stat().st_mode & 0o777 for p in target.rglob("*") if p.is_file()} == {0o644}
    assert {p.stat().st_mode & 0o777 for p in target.rglob("*") if p.is_dir()} == {0o755}


def test_bake_reads_no_token_from_the_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HF_TOKEN", "from-env")
    monkeypatch.setattr(dm, "TOKEN_FILE", str(tmp_path / "absent"))
    assert dm._token() is None


def test_bake_refuses_a_licence_text_that_does_not_match(fake_dir: Path, tmp_path_factory: pytest.TempPathFactory,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "snapshot_download", lambda **k: None)
    bad = tmp_path_factory.mktemp("lic")
    for name in dm.LICENCE_TEXTS:
        (bad / name).write_bytes(b"other")
    with pytest.raises(RuntimeError, match="licence text"):
        dm.bake(tmp_path_factory.mktemp("out"), bad)


# -- U4: the pins against the installed Docling ---------------------------------------------------------------------

def test_pins_match_docling_defaults() -> None:
    from docling.datamodel.pipeline_options import (
        LayoutObjectDetectionOptions,
        ThreadedPdfPipelineOptions,
    )
    from docling.models.utils.hf_model_download import is_pinned_revision

    for pin in PINS:
        assert is_pinned_revision(pin.revision) and len(pin.revision) == 40
        for name, file in pin.files.items():
            assert file.sha256 is None or len(file.sha256) == 64, name
    heron = PINS[0]
    options = ThreadedPdfPipelineOptions().layout_options
    assert isinstance(options, LayoutObjectDetectionOptions)
    assert options.engine_options.engine_type.value == "transformers"
    spec = options.model_spec
    assert spec.repo_id == heron.repo_id
    assert spec.revision == heron.upstream_ref
    assert heron.folder == spec.repo_id.replace("/", "--")
    assert set(PINS[1].modes) == {"accurate", "fast"}
    assert all(f"/{mode}/" in name for mode, names in PINS[1].modes.items() for name in names)


def test_tableformer_download_matches_upstream_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    import docling.models.stages.table_structure.table_structure_model as tsm

    captured: dict[str, Any] = {}

    def fake(**kwargs: object) -> Path:
        captured.update(kwargs)
        return Path("/nowhere")

    monkeypatch.setattr(tsm, "download_hf_model", fake)
    tsm.TableStructureModel.download_models()
    table = PINS[1]
    assert captured["repo_id"] == table.repo_id
    assert captured["revision"] == table.upstream_ref
    assert tsm.TableStructureModel._model_repo_folder == table.folder
    for mode in ("accurate", "fast"):
        assert any(f"/{mode}/" in name for name in table.files)


# -- U5 / U6 ---------------------------------------------------------------------------------------------------------

def test_cli_reports_baked_models_offline(fake_dir: Path, monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[int] = []
    monkeypatch.setattr(dm, "fetch", lambda: calls.append(1) or [])
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    assert dm.main([]) == 0
    out = capsys.readouterr().out
    assert "docling-project/docling-layout-heron (in the image)" in out
    assert "docling-project/docling-models (in the image)" in out
    assert calls == []


def test_cli_off_fills_cache(fake_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv(dm.MODELS_DIR_ENV, "off")
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    monkeypatch.setattr(dm, "fetch", lambda: ["docling-project/docling-models"])
    assert dm.main([]) == 0
    assert capsys.readouterr().out.strip() == "docling-project/docling-models"


def test_cli_off_fills_cache_when_hf_hub_offline_is_whitespace_padded(
    fake_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # huggingface_hub does not strip HF_HUB_OFFLINE, so a padded value means online.
    monkeypatch.setenv(dm.MODELS_DIR_ENV, "off")
    monkeypatch.setenv("HF_HUB_OFFLINE", " 1 ")
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    monkeypatch.setattr(dm, "fetch", lambda: ["docling-project/docling-models"])
    assert dm.main([]) == 0
    assert capsys.readouterr().out.strip() == "docling-project/docling-models"


@pytest.mark.parametrize("hf_hub_offline", [None, ""])
def test_cli_off_refuses_when_transformers_offline_is_on_without_hf_hub_offline(
    fake_dir: Path, hf_hub_offline: str | None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(dm.MODELS_DIR_ENV, "off")
    if hf_hub_offline is None:
        monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    else:
        monkeypatch.setenv("HF_HUB_OFFLINE", hf_hub_offline)
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    monkeypatch.setattr(dm, "fetch", lambda: (_ for _ in ()).throw(AssertionError("fetched")))
    assert dm.main([]) == 1
    err = capsys.readouterr().err
    assert "HF_HUB_OFFLINE" in err
    assert "TRANSFORMERS_OFFLINE is on" in err


def test_cli_verify_exit_codes(fake_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert dm.main(["verify", str(fake_dir)]) == 0
    _heron_file(fake_dir, "config.json").unlink()
    assert dm.main(["verify", str(fake_dir)]) == 1
    assert "config.json: missing" in capsys.readouterr().err


def test_non_default_dir_is_hashed_once(fake_dir: Path, tmp_path_factory: pytest.TempPathFactory,
                                        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    other = tmp_path_factory.mktemp("custom")
    import shutil

    shutil.copytree(fake_dir, other, dirs_exist_ok=True)
    monkeypatch.setenv(dm.MODELS_DIR_ENV, str(other))
    counter = {"n": 0}
    real = dm.verify
    monkeypatch.setattr(dm, "verify", lambda *a, **k: counter.__setitem__("n", counter["n"] + 1) or real(*a, **k))
    assert dp._baked_artifacts_path("accurate") == str(other)
    assert dp._baked_artifacts_path("fast") == str(other)
    assert counter["n"] == 1
    # same size, other bytes
    monkeypatch.setattr(dp, "_baked_verified", {})
    weights = other / PINS[0].folder / "model.safetensors"
    weights.write_bytes(b"#" * len(weights.read_bytes()))
    assert dp._baked_artifacts_path("accurate") is None
    (line,) = [r for r in caplog.records if r.getMessage().startswith("docling.models.verify_failed")]
    assert line.levelno == logging.ERROR and "problem_count=1 first=" in line.getMessage()
    assert "model.safetensors" in line.getMessage()
    assert_text_free(caplog.records, str(other))


def test_default_dir_is_never_hashed(fake_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: object, **k: object) -> list[str]:
        raise AssertionError("hashed")

    monkeypatch.setattr(dm, "verify", boom)
    assert dp._baked_artifacts_path("accurate") == str(fake_dir)
    monkeypatch.setenv(dm.MODELS_DIR_ENV, str(fake_dir))
    assert dp._baked_artifacts_path("accurate") == str(fake_dir)


def test_a_rebuild_inside_the_cache_clear_window_never_reads_the_rejected_dir(
    fake_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A converter another thread builds between ``cache_clear()`` and the flag must not read the rejected directory:
    the flag is set first. ``cache_clear`` here clears and then asks for the converter, as that thread would."""
    built: list[_Converter] = []

    def probe(conv: _Converter) -> None:
        if conv.artifacts is not None:
            raise ValueError("rejected")

    @functools.lru_cache(maxsize=1)
    def get() -> _Converter:
        conv = _Converter(dp._baked_artifacts_path("accurate"), probe)
        built.append(conv)
        return conv

    real_clear = get.cache_clear

    def clear_then_race() -> None:
        real_clear()
        get()

    monkeypatch.setattr(get, "cache_clear", clear_then_race, raising=False)
    monkeypatch.setattr(dp, "_get_converter", get)
    monkeypatch.setattr(dp, "_pdf_probe_done", False)
    monkeypatch.setattr(dp, "require_off_loop", lambda: None)
    conv = dp._pdf_converter()
    assert conv.artifacts is None, "the PDF converter after a rejected probe still reads the rejected directory"
    assert dp._converter_for("a.pdf", b"%PDF-").artifacts is None


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("[enforce fail at alloc_cpu.cpp:117] . DefaultCPUAllocator: can't allocate memory: you tried to allocate 1 bytes"),
        RuntimeError("CUDA out of memory. Tried to allocate 20.00 MiB"),
    ],
    ids=["cpu_allocator", "out_of_memory"],
)
def test_a_torch_allocation_failure_in_the_probe_is_raised_not_latched(
    converters: types.SimpleNamespace, caplog: pytest.LogCaptureFixture, failure: RuntimeError
) -> None:
    converters.fail = failure
    caplog.set_level(logging.INFO)
    with pytest.raises(RuntimeError, match="allocate|out of memory"):
        dp._pdf_converter()
    assert dp._baked_disabled is False and dp._pdf_probe_done is False
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]
    converters.fail = None
    assert dp._pdf_converter().artifacts is not None, "the next PDF still reads the image's models"


def test_an_allocation_failure_behind_another_error_counts_too() -> None:
    try:
        try:
            raise RuntimeError("DefaultCPUAllocator: can't allocate memory")
        except RuntimeError as inner:
            raise ValueError("could not load the layout model") from inner
    except ValueError as outer:
        assert dp._is_out_of_memory(outer)
    assert not dp._is_out_of_memory(RuntimeError("layer shape mismatch"))


# -- review fixes ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "name", ["config.json", "preprocessor_config.json"],
)
def test_verify_hashes_the_small_config_files_too(fake_dir: Path, name: str) -> None:
    path = _heron_file(fake_dir, name)
    path.write_bytes(b"#" * len(path.read_bytes()))  # same size, other bytes
    assert any(p.startswith(f"{PINS[0].folder}/{name}: sha256") for p in dm.verify(fake_dir))


def test_verify_hashes_both_tableformer_configs(fake_dir: Path) -> None:
    for mode in ("accurate", "fast"):
        path = fake_dir / PINS[1].folder / f"model_artifacts/tableformer/{mode}/tm_config.json"
        path.write_bytes(b"#" * len(path.read_bytes()))
    problems = dm.verify(fake_dir)
    assert sum("tm_config.json: sha256" in p for p in problems) == 2, problems


def test_every_real_pin_has_a_sha256() -> None:
    missing = [f"{m.folder}/{n}" for m in PINS for n, f in m.files.items() if not f.sha256 or len(f.sha256) != 64]
    assert missing == []


@pytest.mark.parametrize("content", ["", "altered"])
def test_verify_reports_a_notice_that_is_not_the_text_bake_writes(fake_dir: Path, content: str) -> None:
    (fake_dir / "NOTICE").write_text(content)
    assert dm.verify(fake_dir) == ["NOTICE: not the text bake writes"]


def test_verify_reports_an_unreadable_file_instead_of_raising(fake_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(path: Path) -> str:
        raise PermissionError(errno.EACCES, "denied", str(path))

    monkeypatch.setattr(dm, "_sha256", denied)
    problems = dm.verify(fake_dir)
    assert problems and all("unreadable (PermissionError)" in p for p in problems), problems
    assert not any(str(fake_dir) in p for p in problems), "no path or errno text in a problem line"


def test_an_unreadable_named_directory_selects_the_hub_not_an_exception(
    fake_dir: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    other = tmp_path_factory.mktemp("unreadable")
    shutil.copytree(fake_dir, other, dirs_exist_ok=True)
    monkeypatch.setenv(dm.MODELS_DIR_ENV, str(other))
    monkeypatch.setattr(dm, "_sha256", lambda p: (_ for _ in ()).throw(PermissionError(errno.EACCES, "denied")))
    assert dp._baked_choice("accurate")[1:] == ("hub", "verify_failed")


def test_an_out_of_memory_while_verifying_is_raised(fake_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dm, "_sha256", lambda p: (_ for _ in ()).throw(OSError(errno.ENOMEM, "no memory")))
    with pytest.raises(OSError, match="no memory"):
        dm.verify(fake_dir)


def test_bake_checks_the_licence_texts_before_any_download(
    fake_dir: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import huggingface_hub

    def no_download(**kwargs: object) -> None:
        raise AssertionError("a model was downloaded before the licence texts were checked")

    monkeypatch.setattr(huggingface_hub, "snapshot_download", no_download)
    monkeypatch.setattr(dm, "__file__", str(tmp_path_factory.mktemp("no_licences") / "docling_models.py"))
    with pytest.raises(RuntimeError, match=r"licence text .* missing or does not match"):
        dm.bake(tmp_path_factory.mktemp("out"))


def test_cli_fills_the_cache_when_a_named_directory_fails_the_parsers_check(
    fake_dir: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    other = tmp_path_factory.mktemp("custom")
    shutil.copytree(fake_dir, other, dirs_exist_ok=True)
    weights = other / PINS[0].folder / "model.safetensors"
    weights.write_bytes(b"#" * len(weights.read_bytes()))  # complete by size, rejected by the parser's hash check
    monkeypatch.setenv(dm.MODELS_DIR_ENV, str(other))
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    calls: list[int] = []
    monkeypatch.setattr(dm, "fetch", lambda: calls.append(1) or ["docling-project/docling-models"])
    assert dm.main([]) == 0
    assert calls == [1]


def test_cli_keeps_the_no_download_shortcut_for_a_valid_named_directory(
    fake_dir: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    other = tmp_path_factory.mktemp("custom_ok")
    shutil.copytree(fake_dir, other, dirs_exist_ok=True)
    monkeypatch.setenv(dm.MODELS_DIR_ENV, str(other))
    monkeypatch.setattr(dm, "fetch", lambda: (_ for _ in ()).throw(AssertionError("fetched")))
    assert dm.main([]) == 0


def _gated_docling(monkeypatch: pytest.MonkeyPatch, release: threading.Event, started: threading.Event) -> list[Any]:
    """Docling's classes, replaced by recorders: the first converter built reads its directory, then waits for
    *release* before it is returned, as a build that is slow while another thread rejects the models."""
    import docling.datamodel.pipeline_options as po
    import docling.document_converter as dc

    built: list[Any] = []
    gate = {"first": True}

    class Options:
        def __init__(self, **kwargs: object) -> None:
            self.artifacts_path = kwargs["artifacts_path"]

    def make(**kwargs: object) -> _Converter:
        # ``PdfFormatOption`` is replaced below by a function returning its options.
        options = kwargs["format_options"]
        conv = _Converter(next(iter(options.values())).artifacts_path, lambda c: None)
        if gate.pop("first", False):
            started.set()
            assert release.wait(10), "the test did not release the first build"
        built.append(conv)
        return conv

    def initialize_pipeline(self: _Converter, fmt: object) -> None:
        if self.artifacts is not None:
            raise ValueError("rejected")

    monkeypatch.setattr(po, "ThreadedPdfPipelineOptions", Options)
    monkeypatch.setattr(dc, "PdfFormatOption", lambda **k: k["pipeline_options"])
    monkeypatch.setattr(dc, "WordFormatOption", lambda **k: types.SimpleNamespace(artifacts_path=None))
    monkeypatch.setattr(dc, "MarkdownFormatOption", lambda **k: types.SimpleNamespace(artifacts_path=None))
    monkeypatch.setattr(dc, "DocumentConverter", make)
    monkeypatch.setattr(_Converter, "initialize_pipeline", initialize_pipeline)
    return built


class _SpyLock:
    """The converter lock, reporting who holds it and when the PDF thread asks for it: the DOCX build must be held
    under the lock (``holder``), and the PDF thread is then known to be waiting behind it (``asked``), so no timer is
    needed to learn either."""

    def __init__(self, asked: threading.Event) -> None:
        self._lock, self._asked = threading.RLock(), asked
        self.holder: str | None = None
        self._depth = 0

    def acquire(self, *args: object, **kwargs: object) -> bool:
        name = threading.current_thread().name
        if name == "pdf":
            self._asked.set()
        got = self._lock.acquire(*args, **kwargs)
        if got:
            self.holder, self._depth = name, self._depth + 1
        return got

    def release(self) -> None:
        self._depth -= 1
        if self._depth == 0:
            self.holder = None
        self._lock.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()


def test_a_converter_built_while_the_models_are_rejected_cannot_replace_the_rebuilt_one(
    fake_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A DOCX parse that read the image's directory before it was rejected finishes after the PDF thread rejected the
    models: its converter must not be stored over the Hub one, or every later PDF would read the rejected directory
    again. Only events order the threads: the DOCX build is held, the PDF thread must reach the converter lock (which
    it cannot take, so it cannot finish), and only then is the build released. Every wait is bounded, so a
    regression fails the test instead of hanging it."""
    release, started, asked = threading.Event(), threading.Event(), threading.Event()
    pdf_done = threading.Event()
    _gated_docling(monkeypatch, release, started)
    monkeypatch.setattr(dp, "_converter", None)
    monkeypatch.setattr(dp, "_pdf_probe_done", False)
    spy = _SpyLock(asked)
    monkeypatch.setattr(dp, "_converter_lock", spy)
    monkeypatch.setattr(dp, "require_off_loop", lambda: None)

    def pdf() -> None:
        dp._converter_for("a.pdf", b"%PDF-")
        pdf_done.set()

    docx = threading.Thread(target=lambda: dp._converter_for("a.docx", b"PK\x03\x04"), name="docx")
    pdf_thread = threading.Thread(target=pdf, name="pdf")
    try:
        docx.start()
        assert started.wait(10), "the first build did not start"
        assert spy.holder == "docx", "the DOCX build runs outside the converter lock"
        pdf_thread.start()
        assert asked.wait(10), "the PDF thread never went through the converter lock"
        assert not pdf_done.is_set(), "the PDF thread finished while the DOCX build was held"
    finally:
        release.set()
        # A failed assertion can leave the PDF thread unstarted, and joining it would raise over that assertion.
        for thread in (docx, pdf_thread):
            if thread.ident is not None:
                thread.join(20)
    assert not docx.is_alive() and not pdf_thread.is_alive()
    assert dp._baked_disabled is True
    assert dp._converter_for("b.pdf", b"%PDF-").artifacts is None, "a later PDF reads the rejected directory"
    assert dp._get_converter().artifacts is None


def test_licences_the_service_user_cannot_reach_are_a_finding_not_an_exception(
    fake_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Path.is_file

    def is_file(self: Path) -> bool:
        if "LICENSES" in self.parts:
            raise PermissionError(errno.EACCES, "denied")
        return real(self)

    monkeypatch.setattr(Path, "is_file", is_file)
    problems = dm.verify(fake_dir)
    assert problems and all("unreadable (PermissionError)" in p for p in problems), problems


def test_bake_passes_no_token_at_all_when_the_secret_is_absent(
    fake_dir: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import huggingface_hub

    seen: list[object] = []
    monkeypatch.setattr(huggingface_hub, "snapshot_download", lambda **k: seen.append(k["token"]))
    monkeypatch.setattr(dm, "TOKEN_FILE", str(fake_dir / "absent"))
    monkeypatch.setenv("HF_TOKEN", "from-the-environment")
    with pytest.raises(RuntimeError):  # nothing was written, so the check after the download fails
        dm.bake(tmp_path_factory.mktemp("out"), fake_dir / "LICENSES")
    assert seen and all(token is False for token in seen), seen


def test_the_cache_fill_refuses_when_docling_would_read_an_operator_directory(
    fake_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(dm.MODELS_DIR_ENV, "off")
    monkeypatch.setenv("docling_artifacts_path", "/models")  # Docling's settings read the name without case
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    monkeypatch.setattr(dm, "fetch", lambda: (_ for _ in ()).throw(AssertionError("fetched")))
    assert dm.main([]) == 1
    assert "DOCLING_ARTIFACTS_PATH is set" in capsys.readouterr().err


def test_a_lower_case_operator_setting_wins_over_the_image(fake_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("docling_artifacts_path", "/models")
    assert dp._baked_choice("accurate") == (None, "operator", None)
    monkeypatch.setenv("docling_artifacts_path", "  ")
    assert dp._baked_choice("accurate")[1] == "image"


def test_a_zip_document_named_pdf_does_not_probe_the_pdf_models(converters: types.SimpleNamespace) -> None:
    dp._converter_for("scan.pdf", b"PK\x03\x04")
    assert converters.probes == 0
    dp._converter_for("a.pdf", b"")  # the bytes name no format: the suffix decides
    assert converters.probes == 1


def test_the_first_pdf_logs_the_source_the_converter_was_built_with(
    fake_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The directory goes incomplete after the converter was built from it: the converter still reads it, so the probe
    runs and the line says ``image`` (not the ``hub reason=incomplete`` a fresh look would give)."""
    release, started = threading.Event(), threading.Event()
    release.set()
    _gated_docling(monkeypatch, release, started)
    monkeypatch.setattr(dp, "_converter", None)
    monkeypatch.setattr(dp, "_pdf_probe_done", False)
    monkeypatch.setattr(dp, "require_off_loop", lambda: None)
    caplog.set_level(logging.INFO)
    built = dp._get_converter()
    assert built.artifacts == str(fake_dir)
    (fake_dir / PINS[0].folder / "config.json").unlink()
    probed: list[object] = []
    monkeypatch.setattr(_Converter, "initialize_pipeline", lambda self, fmt: probed.append(self.artifacts))
    assert dp._pdf_converter() is built
    assert probed == [str(fake_dir)], "the converter that reads the directory was not probed"
    assert [r.getMessage() for r in caplog.records if r.getMessage().startswith("docling.models.source")] == [
        "docling.models.source source=image"
    ]


def test_an_out_of_memory_while_checking_the_image_dir_is_raised_not_latched(
    converters: types.SimpleNamespace, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The image directory is only size-checked (complete()), never hashed: a lack of memory there says nothing about it.
    real_stat = Path.stat

    def stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if fake_dir in self.parents:
            raise OSError(errno.ENOMEM, "no memory")
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", stat)
    with pytest.raises(OSError, match="no memory"):
        dp._pdf_converter()
    assert dp._baked_disabled is False and dp._pdf_probe_done is False

    monkeypatch.setattr(Path, "stat", real_stat)
    dp._pdf_converter()
    assert converters.built[-1].artifacts == str(fake_dir)


def test_complete_raises_an_out_of_memory_and_reads_other_stat_failures_as_incomplete(
    fake_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_stat = Path.stat
    failure: list[OSError] = []

    def stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if failure and fake_dir in self.parents:
            raise failure[0]
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", stat)
    assert dm.complete(fake_dir, "accurate") is True
    failure.append(OSError(errno.ENOMEM, "no memory"))
    with pytest.raises(OSError, match="no memory"):
        dm.complete(fake_dir, "accurate")
    failure[0] = PermissionError(errno.EACCES, "denied")
    assert dm.complete(fake_dir, "accurate") is False

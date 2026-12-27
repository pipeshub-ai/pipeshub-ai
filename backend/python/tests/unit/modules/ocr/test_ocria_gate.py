"""OCRia-nano-1 is off by default and refused until an admin has accepted its licence and installed it."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.modules.ocr import ocria
from app.modules.ocr.cpu_chain import CpuOcrProvider
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.ocria import (
    LICENSE_ID,
    LICENSE_URL,
    OcriaProvider,
    enable,
    lit_path,
    ocria_status,
    page_from_items,
)
from app.modules.ocr.selection import OcrRoute, build_provider

LOG = logging.getLogger("test.ocr.ocria")


def _install(root: Path, *, license_id: str = LICENSE_ID, accepted: bool = True, runtime: bool = True, models: bool = True) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "ENABLED.json").write_text(json.dumps({"license": license_id, "accepted": accepted}), encoding="utf-8")
    if runtime:
        lit_path(root).parent.mkdir(parents=True, exist_ok=True)
        lit_path(root).write_text("#!/bin/sh\n", encoding="utf-8")
    if models:
        (root / "models" / "ocria-nano").mkdir(parents=True, exist_ok=True)


def _env(root: Path, enabled: str | None = "true") -> dict[str, str]:
    env = {"OCR_OCRIA_DIR": str(root)}
    if enabled is not None:
        env["OCR_OCRIA_ENABLED"] = enabled
    return env


def test_it_is_off_by_default_even_when_installed(tmp_path: Path) -> None:
    _install(tmp_path)

    assert ocria_status(_env(tmp_path, enabled=None)).reason == "off"
    assert ocria_status(_env(tmp_path, enabled="yes")).reason == "off"
    assert ocria_status({}).ready is False


@pytest.mark.parametrize(
    ("install", "reason"),
    [
        (None, "license_not_accepted"),
        ({"license_id": "apache-2.0"}, "license_not_accepted"),
        ({"accepted": False}, "license_not_accepted"),
        ({"runtime": False}, "runtime_missing"),
        ({"models": False}, "models_missing"),
        ({}, "ready"),
    ],
    ids=["nothing", "other-licence", "not-accepted", "no-runtime", "no-weights", "ready"],
)
def test_switched_on_it_is_refused_until_every_part_is_there(tmp_path: Path, install: dict | None, reason: str) -> None:
    if install is not None:
        _install(tmp_path, **install)

    status = ocria_status(_env(tmp_path))

    assert (status.ready, status.reason) == (reason == "ready", reason)


def _cpu_route() -> OcrRoute:
    return OcrRoute("cpu_local", "mode")


def test_the_cpu_route_uses_the_default_engines_unless_ocria_is_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for name, value in _env(tmp_path).items():
        monkeypatch.setenv(name, value)
    caplog.set_level(logging.WARNING, logger=LOG.name)

    not_ready = build_provider(_cpu_route(), limits=OcrLimits(), config=MagicMock(), logger=LOG)
    _install(tmp_path)
    ready = build_provider(_cpu_route(), limits=OcrLimits(), config=MagicMock(), logger=LOG)
    monkeypatch.delenv("OCR_OCRIA_ENABLED")
    off = build_provider(_cpu_route(), limits=OcrLimits(), config=MagicMock(), logger=LOG)

    assert isinstance(not_ready, CpuOcrProvider) and isinstance(off, CpuOcrProvider)
    assert isinstance(ready, OcriaProvider)
    assert [r.reason for r in caplog.records if r.getMessage() == "ocr.ocria.not_ready"] == ["license_not_accepted"]  # type: ignore[attr-defined]


def test_enabling_without_accepting_the_licence_installs_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit, match="accept-license"):
        enable(tmp_path / "ocria", accept_license=False)

    out = capsys.readouterr().out
    assert LICENSE_URL in out and "Open RAIL-M" in out and "meets its terms" in out
    assert not (tmp_path / "ocria").exists()


def test_enabling_records_the_acceptance_after_installing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kw: object) -> MagicMock:
        calls.append(command)
        if command[0] == "npm":
            lit_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
            lit_path(tmp_path).write_text("", encoding="utf-8")
        else:
            (tmp_path / "models" / "ocria-nano").mkdir(parents=True, exist_ok=True)
        return MagicMock(returncode=0)

    monkeypatch.setattr(ocria.subprocess, "run", fake_run)
    enable(tmp_path, accept_license=True, from_dir="/offline/ocria")

    assert calls[0][:3] == ["npm", "ci", "--ignore-scripts"]
    assert calls[1][-4:] == ["pull", "ocria-nano", "--from", "/offline/ocria"]
    assert json.loads((tmp_path / "runtime" / "package-lock.json").read_text())["packages"]["node_modules/@llamaindex/liteparse"]["license"] == "Apache-2.0"
    assert ocria_status(_env(tmp_path)).ready


def test_the_runtime_is_locked_with_integrity_and_no_install_scripts() -> None:
    lock = json.loads((Path(ocria.__file__).with_name("liteparse") / "package-lock.json").read_text())
    packages = {k: v for k, v in lock["packages"].items() if k}

    assert lock["lockfileVersion"] == 3
    assert packages["node_modules/@llamaindex/liteparse"]["version"] == "2.22.0"
    assert all(v.get("integrity", "").startswith("sha512-") for v in packages.values())
    assert not any(v.get("hasInstallScript") for v in packages.values())


def test_line_items_in_points_become_lines_with_words_along_them() -> None:
    page = {"width": 600, "height": 800, "text_items": [
        {"text": "Invoice 0931", "x": 60, "y": 80, "width": 120, "height": 16, "confidence": 0.98},
        {"text": "   ", "x": 0, "y": 0, "width": 1, "height": 1},
    ]}

    out = page_from_items(page, 7)

    assert (out.page_number, out.text) == (7, "Invoice 0931")
    line = out.lines[0]
    assert line.bbox == pytest.approx((0.1, 0.1, 0.3, 0.12))
    assert line.words[0].bbox[0] == pytest.approx(0.1) and line.words[1].bbox[2] == pytest.approx(0.3)
    assert line.words[0].confidence == pytest.approx(0.98)


def test_a_long_scan_is_read_in_batches_so_its_pages_are_not_all_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Twenty pages go to LiteParse eight at a time: at most a batch of rendered pages is held at once, and every
    page is read, in its own number."""
    import json
    import subprocess

    import pypdfium2

    from app.modules.ocr import ocria
    from app.modules.ocr.limits import OcrLimits
    from tests.unit.modules.ocr.samples import scan_pdf

    _install(tmp_path)
    batches: list[int] = []

    def fake_lit(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        source, target = command[2], command[command.index("-o") + 1]
        count = len(pypdfium2.PdfDocument(source))
        batches.append(count)
        item = {"text": "Invoice", "x": 10, "y": 10, "width": 50, "height": 10, "confidence": 0.9}
        Path(target).write_text(json.dumps({"pages": [{"width": 600, "height": 800, "text_items": [item]}] * count}))
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(ocria.subprocess, "run", fake_lit)
    result = ocria.ocria_pages(scan_pdf([["a"]] * 20, dpi=50), list(range(1, 21)), OcrLimits(), 120.0, str(tmp_path))

    assert batches == [8, 8, 4]
    assert [p.page_number for p in result.pages] == list(range(1, 21)) and result.failed_pages == ()


def test_a_batch_that_fails_after_others_were_read_keeps_what_was_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import subprocess

    import pypdfium2

    from app.modules.ocr import ocria
    from app.modules.ocr.limits import OcrLimits
    from tests.unit.modules.ocr.samples import scan_pdf

    _install(tmp_path)
    runs: list[int] = []

    def flaky_lit(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        runs.append(1)
        if len(runs) == 2:
            return subprocess.CompletedProcess(command, 1, b"", b"crash")
        source, target = command[2], command[command.index("-o") + 1]
        count = len(pypdfium2.PdfDocument(source))
        item = {"text": "Invoice", "x": 10, "y": 10, "width": 50, "height": 10, "confidence": 0.9}
        Path(target).write_text(json.dumps({"pages": [{"width": 600, "height": 800, "text_items": [item]}] * count}))
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(ocria.subprocess, "run", flaky_lit)
    result = ocria.ocria_pages(scan_pdf([["a"]] * 20, dpi=50), list(range(1, 21)), OcrLimits(), 120.0, str(tmp_path))

    assert [p.page_number for p in result.pages] == [*range(1, 9), *range(17, 21)]
    assert result.failed_pages == tuple(range(9, 17))


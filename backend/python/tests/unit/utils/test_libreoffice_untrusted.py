"""LibreOffice opens files of users: it sees none of the service's secrets, runs no macro and loads nothing they link to."""
from __future__ import annotations

import json
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from app.utils import libreoffice_convert, pdf_stream_conversion

# Stands in for LibreOffice: writes the output, and beside it what it was started with.
_FAKE = """#!{python}
import json, os, sys, urllib.parse, urllib.request
args = sys.argv[1:]
if args == ["--version"]:
    sys.exit(0)
profile = next(a for a in args if a.startswith("-env:UserInstallation=")).split("=", 1)[1]
where = urllib.request.url2pathname(urllib.parse.urlparse(profile).path)
out, source = args[args.index("--outdir") + 1], args[-1]
target = args[args.index("--convert-to") + 1].split(":")[0]
stem = os.path.splitext(os.path.basename(source))[0]
open(os.path.join(out, stem + "." + target), "wb").write(b"%PDF-1.4 made")
seen = {{"env": dict(os.environ), "settings": open(where + "/user/registrymodifications.xcu").read()}}
json.dump(seen, open({report!r}, "w"))
"""
_OOR = "{http://openoffice.org/2001/registry}"


@pytest.fixture
def started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A folder on PATH with a stand-in for both names of the program; where it reports how it was started."""
    report = tmp_path / "started.json"
    folder = tmp_path / "bin"
    folder.mkdir()
    for name in ("soffice", "libreoffice"):
        program = folder / name
        program.write_text(_FAKE.format(python=sys.executable, report=str(report)))
        program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:{Path(shutil.which('which') or '/usr/bin/which').parent}")
    monkeypatch.setenv("MONGO_URI", "mongodb://app:the-password@db")
    monkeypatch.setenv("LC_SECRET_TOKEN", "x")
    monkeypatch.setenv("LANG", "C.UTF-8")
    return report


def _check(report: Path) -> None:
    seen = json.loads(report.read_text())
    assert "the-password" not in json.dumps(seen["env"])
    assert not {"MONGO_URI", "LC_SECRET_TOKEN"} & set(seen["env"])
    assert seen["env"]["LANG"] == "C.UTF-8"
    settings = {
        f"{item.get(_OOR + 'path')}/{prop.get(_OOR + 'name')}": prop.findtext("value")
        for item in ET.fromstring(seen["settings"])
        for prop in item
    }
    scripting = "/org.openoffice.Office.Common/Security/Scripting"
    assert settings[f"{scripting}/BlockUntrustedRefererLinks"] == "true"
    assert settings[f"{scripting}/DisableMacrosExecution"] == "true"
    assert settings["/org.openoffice.Office.Writer/Content/Update/Link"] == "0"
    assert settings["/org.openoffice.Office.Calc/Content/Update/Link"] == "1"


async def test_a_file_to_index_is_converted_without_the_services_secrets(started: Path) -> None:
    assert await libreoffice_convert.convert_with_libreoffice(b"x", "doc", "docx", probe=False) == b"%PDF-1.4 made"
    _check(started)


async def test_a_preview_is_converted_without_the_services_secrets(started: Path, tmp_path: Path) -> None:
    source = tmp_path / "a.doc"
    source.write_bytes(b"x")
    pdf, _ = await pdf_stream_conversion._run_soffice(str(source), str(tmp_path), timeout=30)
    assert pdf
    _check(started)


async def test_a_kept_profile_keeps_what_the_program_wrote_into_it(started: Path, tmp_path: Path) -> None:
    kept = tmp_path / "kept"
    libreoffice_convert.safe_profile(kept)
    settings = kept / "user" / "registrymodifications.xcu"
    settings.write_text(settings.read_text().replace("</oor:items>", "<!-- by the program --></oor:items>"))
    await libreoffice_convert.convert_with_libreoffice(b"x", "ppt", "pptx", probe=False, profile_dir=kept)
    assert "by the program" in settings.read_text()
    _check(started)

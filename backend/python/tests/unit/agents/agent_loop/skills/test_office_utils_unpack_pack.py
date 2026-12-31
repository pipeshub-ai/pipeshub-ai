"""office-utils ``unpack.py`` writes parts only inside its output folder, and ``unpack.py``/``pack.py`` read XML
parts without a DOCTYPE."""

from __future__ import annotations

import importlib.util
import os
import stat
import sys
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

SCRIPTS = (
    Path(__file__).resolve().parents[5]
    / "app" / "agents" / "agent_loop" / "skills" / "builtin_packs" / "office-utils" / "scripts"
)

CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    "</Types>"
)
RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="word/document.xml"/>'
    "</Relationships>"
)
DOCUMENT = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    "<w:body><w:p><w:r><w:t>Hello world</w:t></w:r></w:p></w:body></w:document>"
)
ENTITY_PART = (
    '<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa">'
    '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]><l>&b;</l>'
)


def _load(name: str, mp: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    mp.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def unpack() -> Iterator[ModuleType]:
    with pytest.MonkeyPatch.context() as mp:
        yield _load("unpack", mp)


@pytest.fixture(scope="module")
def pack(unpack: ModuleType) -> Iterator[ModuleType]:
    # pack.py puts its own folder on sys.path and imports unpack; both are undone after the module.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sys, "path", list(sys.path))
        yield _load("pack", mp)


def _docx(path: Path, extra: dict[str, str] | None = None) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES)
        zf.writestr("_rels/.rels", RELS)
        zf.writestr("word/document.xml", DOCUMENT)
        for name, text in (extra or {}).items():
            zf.writestr(name, text)
    return path


def _files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    "name",
    [
        "../escaped.txt",
        "a/../../escaped.txt",
        "word/../../escaped.txt",
        "/abs/escaped.txt",
        "..\\escaped.txt",
        "word\\..\\..\\escaped.txt",
        "C:/escaped.txt",
        "C:escaped.txt",
        "word/..",
        ".",
        "..",
        "./../escaped.txt",
        "a/./../../escaped.txt",
        "word//../../escaped.txt",
        "//escaped.txt",
        "c:/escaped.txt",
        "z:escaped.txt",
        "\\\\server\\share\\escaped.txt",
    ],
)
def test_unpack_refuses_a_part_name_outside_the_folder(unpack: ModuleType, tmp_path: Path, name: str) -> None:
    source = _docx(tmp_path / "in.docx", {name: "x"})
    out = tmp_path / "work" / "out"

    with pytest.raises(SystemExit, match="nothing unpacked"):
        unpack.unpack(str(source), str(out))

    # Nothing is written, inside or outside the output folder.
    assert _files(tmp_path / "work") == set()
    assert _files(tmp_path) == {"in.docx"}


def test_unpack_refuses_a_symlink_member(unpack: ModuleType, tmp_path: Path) -> None:
    source = _docx(tmp_path / "in.docx")
    with zipfile.ZipFile(source, "a") as zf:
        info = zipfile.ZipInfo("word/link.xml")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")
    out = tmp_path / "out"

    with pytest.raises(SystemExit, match="nothing unpacked"):
        unpack.unpack(str(source), str(out))
    assert _files(out) == set()


def test_unpack_refuses_a_part_under_a_symlinked_folder(unpack: ModuleType, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    os.symlink(outside, out / "word")
    source = _docx(tmp_path / "in.docx")

    with pytest.raises(SystemExit, match="resolves outside"):
        unpack.unpack(str(source), str(out))
    assert _files(outside) == set()


def test_unpack_refuses_a_package_over_the_total_size_limit(
    unpack: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert unpack.MAX_TOTAL_UNPACKED_BYTES == 256 * 1024 * 1024
    monkeypatch.setattr(unpack, "MAX_TOTAL_UNPACKED_BYTES", 4096)
    # Each part is small; together they pass the limit, and compress to almost nothing.
    source = _docx(tmp_path / "in.docx", {f"word/media/p{i}.bin": "0" * 2048 for i in range(3)})
    out = tmp_path / "out"

    with pytest.raises(SystemExit, match="unpacks to over"):
        unpack.unpack(str(source), str(out))
    assert _files(out) == set()

    monkeypatch.setattr(unpack, "MAX_TOTAL_UNPACKED_BYTES", 64 * 1024)
    unpack.unpack(str(source), str(out))
    assert "word/media/p2.bin" in _files(out)


def test_unpack_reads_each_duplicate_name_once_by_its_own_entry(
    unpack: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Many tiny entries and one large one, all of one name: the limit counts each once, so the reads must too.
    source = tmp_path / "dup.docx"
    with zipfile.ZipFile(source, "w") as zf, pytest.warns(UserWarning, match="Duplicate name"):
        for _ in range(20):
            zf.writestr("word/media/x.bin", "a")
        zf.writestr("word/media/x.bin", "b" * 1000)
    read: list[int] = []
    real = zipfile.ZipFile.read

    def counted(self: zipfile.ZipFile, name: object, pwd: bytes | None = None) -> bytes:
        data = real(self, name, pwd)
        read.append(len(data))
        return data

    monkeypatch.setattr(zipfile.ZipFile, "read", counted)
    unpack.unpack(str(source), str(tmp_path / "out"))
    assert sum(read) == 20 + 1000
    assert (tmp_path / "out" / "word/media/x.bin").read_bytes() == b"b" * 1000   # the last entry's bytes, as before


def test_parse_xml_refuses_a_doctype(unpack: ModuleType) -> None:
    with pytest.raises(ValueError, match="DOCTYPE"):
        unpack.parse_xml(ENTITY_PART.encode())
    external = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/hostname">]><r>&x;</r>'
    with pytest.raises(ValueError, match="DOCTYPE"):
        unpack.parse_xml(external)
    assert unpack.parse_xml(DOCUMENT.encode()).documentElement.tagName == "w:document"


def test_unpack_leaves_a_doctype_part_unexpanded(unpack: ModuleType, tmp_path: Path) -> None:
    source = _docx(tmp_path / "in.docx", {"word/extra.xml": ENTITY_PART})
    out = tmp_path / "out"

    unpack.unpack(str(source), str(out))

    assert (out / "word" / "extra.xml").read_text() == ENTITY_PART


def test_pack_refuses_a_doctype_part(unpack: ModuleType, pack: ModuleType, tmp_path: Path) -> None:
    out = tmp_path / "out"
    unpack.unpack(str(_docx(tmp_path / "in.docx")), str(out))
    (out / "word" / "document.xml").write_text(ENTITY_PART)

    with pytest.raises(SystemExit, match="word/document.xml"):
        pack.pack(str(out), str(tmp_path / "packed.docx"))
    assert not (tmp_path / "packed.docx").exists()


def test_a_document_round_trips(unpack: ModuleType, pack: ModuleType, tmp_path: Path) -> None:
    source = _docx(tmp_path / "in.docx", {"word/media/image1.png": "png-bytes"})
    out = tmp_path / "out"
    packed = tmp_path / "packed.docx"

    unpack.unpack(str(source), str(out))
    pack.pack(str(out), str(packed))

    with zipfile.ZipFile(source) as before, zipfile.ZipFile(packed) as after:
        assert after.namelist() == before.namelist()
        assert after.read("word/media/image1.png") == b"png-bytes"
        assert b"Hello world" in after.read("word/document.xml")
    docx = pytest.importorskip("docx")
    assert [p.text for p in docx.Document(str(packed)).paragraphs] == ["Hello world"]


def _all_inside(out: Path, base: Path) -> bool:
    """Every file under ``base`` except the input package resolves inside ``out``."""
    root = str(out.resolve()) + os.sep
    return all(str(p.resolve()).startswith(root) for p in base.rglob("*") if p.is_file() and p.name != "in.docx")


@pytest.mark.parametrize(
    "name",
    [
        "．．/fullwidth.txt",
        "․․/leader.txt",
        "‥/two-dot-leader.txt",
        "word/a∕..∕..∕division-slash.txt",
        "word/./x.xml",
        "...",
        ".../x.txt",
        "CON",
        "Word/Document.xml",
        "word/C:x.txt",
    ],
)
def test_unpack_writes_a_lookalike_part_name_inside_the_folder(
    unpack: ModuleType, tmp_path: Path, name: str
) -> None:
    out = tmp_path / "work" / "out"

    unpack.unpack(str(_docx(tmp_path / "in.docx", {name: "x"})), str(out))

    assert _all_inside(out, tmp_path)


def test_unpack_skips_folder_entries_outside_the_folder(unpack: ModuleType, tmp_path: Path) -> None:
    source = _docx(tmp_path / "in.docx", {"../up/": "", "a/../../up2/": ""})
    out = tmp_path / "work" / "out"

    unpack.unpack(str(source), str(out))

    assert not (tmp_path / "work" / "up").exists()
    assert not (tmp_path / "up2").exists()


def test_unpack_refuses_a_symlink_member_followed_by_a_part_under_it(unpack: ModuleType, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    source = tmp_path / "in.docx"
    with zipfile.ZipFile(source, "w") as zf:
        link = zipfile.ZipInfo("word/sub")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(link, str(outside))
        zf.writestr("word/sub/part.xml", DOCUMENT)

    with pytest.raises(SystemExit, match="nothing unpacked"):
        unpack.unpack(str(source), str(tmp_path / "out"))
    assert _files(outside) == set()
    assert not (tmp_path / "out" / "word").exists()


def test_unpack_keeps_the_last_of_duplicate_part_names(unpack: ModuleType, tmp_path: Path) -> None:
    source = _docx(tmp_path / "in.docx")
    with zipfile.ZipFile(source, "a") as zf, pytest.warns(UserWarning, match="Duplicate name"):
        zf.writestr("word/document.xml", DOCUMENT.replace("Hello world", "Second"))
    out = tmp_path / "out"

    unpack.unpack(str(source), str(out))

    assert "Second" in (out / "word" / "document.xml").read_text()
    assert _all_inside(out, tmp_path)


def test_unpack_with_a_very_long_part_name_writes_nothing_outside(unpack: ModuleType, tmp_path: Path) -> None:
    source = _docx(tmp_path / "in.docx", {"word/" + "a" * 5000 + ".xml": DOCUMENT})
    out = tmp_path / "work" / "out"

    with pytest.raises(OSError):
        unpack.unpack(str(source), str(out))
    assert _all_inside(out, tmp_path)


def test_unpack_to_a_relative_folder(unpack: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    _docx(tmp_path / "in.docx", {"../escaped.txt": "x"})
    with pytest.raises(SystemExit, match="nothing unpacked"):
        unpack.unpack("in.docx", "rel/out")
    assert _files(tmp_path) == {"in.docx"}

    _docx(tmp_path / "in.docx")
    unpack.unpack("in.docx", "rel/out")
    assert (tmp_path / "rel" / "out" / "word" / "document.xml").is_file()


def test_unpack_to_a_symlinked_folder_stays_in_its_target(unpack: ModuleType, tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (tmp_path / "work").mkdir()
    os.symlink(target, tmp_path / "work" / "out")

    unpack.unpack(str(_docx(tmp_path / "in.docx")), str(tmp_path / "work" / "out"))
    assert (target / "word" / "document.xml").is_file()

    with pytest.raises(SystemExit, match="nothing unpacked"):
        unpack.unpack(str(_docx(tmp_path / "in.docx", {"../escaped.txt": "x"})), str(tmp_path / "work" / "out"))
    assert not (tmp_path / "work" / "escaped.txt").exists()
    assert not (tmp_path / "escaped.txt").exists()


@pytest.mark.parametrize("dangling", [False, True])
def test_unpack_refuses_a_symlinked_file_in_the_folder(unpack: ModuleType, tmp_path: Path, dangling: bool) -> None:
    outside = tmp_path / "outside.xml"
    if not dangling:
        outside.write_text("original")
    out = tmp_path / "out"
    (out / "word").mkdir(parents=True)
    os.symlink(outside, out / "word" / "document.xml")

    with pytest.raises(SystemExit, match="resolves outside"):
        unpack.unpack(str(_docx(tmp_path / "in.docx")), str(out))
    if dangling:
        assert not outside.exists()
    else:
        assert outside.read_text() == "original"


@pytest.mark.parametrize("name", ["_rels/.rels", "word/_rels/document.xml.rels"])
def test_unpack_leaves_a_doctype_rels_part_unexpanded(unpack: ModuleType, tmp_path: Path, name: str) -> None:
    out = tmp_path / "out"

    unpack.unpack(str(_docx(tmp_path / "in.docx", {name: ENTITY_PART})), str(out))

    assert (out / name).read_text() == ENTITY_PART


def test_a_non_xml_part_with_a_doctype_is_copied_as_is(unpack: ModuleType, pack: ModuleType, tmp_path: Path) -> None:
    out = tmp_path / "out"
    unpack.unpack(str(_docx(tmp_path / "in.docx", {"word/drawing.vml": ENTITY_PART})), str(out))
    assert (out / "word" / "drawing.vml").read_text() == ENTITY_PART

    pack.pack(str(out), str(tmp_path / "packed.docx"))
    with zipfile.ZipFile(tmp_path / "packed.docx") as zf:
        assert zf.read("word/drawing.vml").decode() == ENTITY_PART


@pytest.mark.parametrize(
    "data",
    [
        ENTITY_PART.replace('version="1.0"', 'version="1.0" encoding="UTF-16"').encode("utf-16"),
        b"\xff\xfe" + ENTITY_PART.replace('version="1.0"', 'version="1.0" encoding="UTF-16"').encode("utf-16-le"),
        b"\xfe\xff" + ENTITY_PART.replace('version="1.0"', 'version="1.0" encoding="UTF-16"').encode("utf-16-be"),
        ENTITY_PART.encode("utf-8-sig"),
        ENTITY_PART.replace('version="1.0"', 'version="1.0" encoding="ISO-8859-1"').encode("latin-1"),
        b'<?xml version="1.0"?><!DOCTYPE r SYSTEM "http://127.0.0.1:1/r.dtd"><r/>',
        b'<?xml version="1.0"?><!DOCTYPE r PUBLIC "-//x//y" "file:///etc/hostname"><r/>',
        b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY % p "x">]><r/>',
        b'<?xml version="1.0"?><!DOCTYPE r [<!ELEMENT r ANY>]><r/>',
        b'<?xml version="1.0"?><!DOCTYPE r><r/>',
    ],
)
def test_parse_xml_refuses_any_doctype(unpack: ModuleType, data: bytes) -> None:
    with pytest.raises(ValueError, match="DOCTYPE"):
        unpack.parse_xml(data)


def test_a_processing_instruction_is_kept(unpack: ModuleType, pack: ModuleType, tmp_path: Path) -> None:
    part = DOCUMENT.replace("?>", '?><?xml-stylesheet type="text/xsl" href="http://127.0.0.1:1/s.xsl"?>', 1)
    out = tmp_path / "out"

    unpack.unpack(str(_docx(tmp_path / "in.docx", {"word/pi.xml": part})), str(out))
    assert "xml-stylesheet" in (out / "word" / "pi.xml").read_text()
    pack.pack(str(out), str(tmp_path / "packed.docx"))
    assert (tmp_path / "packed.docx").is_file()


def test_unpack_ignores_directory_entry_size_in_total_limit(
    unpack: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(unpack, "MAX_TOTAL_UNPACKED_BYTES", 4096)
    source = _docx(tmp_path / "in.docx")
    real_infolist = zipfile.ZipFile.infolist

    def infolist_with_dir(self: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
        folder = zipfile.ZipInfo("word/empty/")
        folder.file_size = 1024 * 1024
        return [*real_infolist(self), folder]

    monkeypatch.setattr(zipfile.ZipFile, "infolist", infolist_with_dir)
    out = tmp_path / "out"

    unpack.unpack(str(source), str(out))

    assert (out / "word" / "document.xml").is_file()

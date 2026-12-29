#!/usr/bin/env python3
"""Unpack a .docx/.pptx/.xlsx Open XML file into a directory tree of its
constituent parts, pretty-printing every .xml part for readable diffs.

Usage: python unpack.py <input.docx|pptx> <output_dir/>
"""
from __future__ import annotations

import json
import os
import stat
import sys
import zipfile
from xml.dom import minidom
from xml.parsers import expat

# The most a package may unpack to, all parts together: a small zip can claim gigabytes (a zip bomb).
MAX_TOTAL_UNPACKED_BYTES = 256 * 1024 * 1024


def unpack(input_path: str, output_dir: str) -> None:
    if not zipfile.is_zipfile(input_path):
        raise SystemExit(f"error: {input_path!r} is not a valid Open XML (zip) file")

    os.makedirs(output_dir, exist_ok=True)
    manifest = {"entry_order": []}

    with zipfile.ZipFile(input_path, "r") as zf:
        # Every part name is checked before anything is written.
        dest_paths = {info.filename: _dest_path(output_dir, info) for info in zf.infolist() if not info.is_dir()}
        # Each part's declared size bounds what reading it yields (zipfile stops there), so the sum is a true limit.
        total = sum(info.file_size for info in zf.infolist() if not info.is_dir())
        if total > MAX_TOTAL_UNPACKED_BYTES:
            raise SystemExit(
                f"error: {input_path!r} unpacks to over {MAX_TOTAL_UNPACKED_BYTES // (1024 * 1024)} MB "
                f"({total // (1024 * 1024)} MB); nothing unpacked"
            )
        for info in zf.infolist():
            # Some writers (pptxgenjs) store folder entries such as "_rels/"; they hold no part, and pack.py
            # recreates folders from the files in them.
            if info.is_dir():
                continue
            manifest["entry_order"].append({
                "name": info.filename,
                "compress_type": info.compress_type,
            })
            # By its own entry: a name read resolves to the last entry of that name, so duplicates would read it again each.
            data = zf.read(info)
            dest_path = dest_paths[info.filename]
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)

            if info.filename.endswith(".xml") or info.filename.endswith(".rels"):
                data = _pretty_print(data, info.filename)

            with open(dest_path, "wb") as f:
                f.write(data)

    manifest_path = os.path.join(output_dir, "_unpack_manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)

    print(f"Unpacked {len(manifest['entry_order'])} parts to {output_dir}")


def _dest_path(output_dir: str, info: zipfile.ZipInfo) -> str:
    """Where a part is written: a relative path inside ``output_dir``, or the unpack stops."""
    name = info.filename
    parts = name.split("/")
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or ":" in parts[0]
        or ".." in parts
        or stat.S_ISLNK(info.external_attr >> 16)
    ):
        raise SystemExit(f"error: part name {name!r} is not a relative path inside the package; nothing unpacked")
    root = os.path.realpath(output_dir)
    dest = os.path.realpath(os.path.join(root, *parts))
    if dest == root or os.path.commonpath([root, dest]) != root:
        raise SystemExit(f"error: part name {name!r} resolves outside {output_dir!r}; nothing unpacked")
    return dest


def parse_xml(data: bytes) -> minidom.Document:
    """``minidom.parseString`` for an Open XML part. A DOCTYPE (never part of Open XML) is refused, so no entity
    declared in one is expanded."""
    checker = expat.ParserCreate()

    def _refuse(*_args: object) -> None:
        raise ValueError("DOCTYPE and entity declarations are not allowed in an Open XML part")

    checker.StartDoctypeDeclHandler = _refuse
    checker.EntityDeclHandler = _refuse
    checker.Parse(data, True)
    return minidom.parseString(data)


def _pretty_print(data: bytes, filename: str) -> bytes:
    # shortcut: minidom holds a whole part as a DOM (several times its size); stream the pretty-print if parts
    # near the 256 MB unpack limit must fit in the sandbox's memory.
    try:
        dom = parse_xml(data)
    except Exception as e:
        print(f"warning: {filename} did not parse as XML ({e}); left untouched", file=sys.stderr)
        return data
    pretty = dom.toprettyxml(indent="  ")
    # minidom inserts blank lines between text-only elements' surrounding
    # tags — collapse them so office-app-sensitive whitespace-in-text-runs
    # doesn't accumulate stray whitespace nodes across an edit/pack cycle.
    lines = [line for line in pretty.splitlines() if line.strip()]
    return ("\n".join(lines) + "\n").encode("utf-8")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: python unpack.py <input.docx|pptx> <output_dir/>")
    unpack(sys.argv[1], sys.argv[2])

"""The reviewed reasons a pinned decision may change, and the rule that says which reason a change has.

Every change from the snapshot pinned on main must match one rule below; anything else is a
change to an existing type's behaviour and fails ``test_pinned_decisions``. Where it can, a rule
checks the new value against main itself: a spelling that differs only in case or parameters
(``any-spelling``), or another spelling of the same type (``alias-spelling``), must now decide exactly as main decided
the plain spelling.

A cell's ``tier`` and ``kind`` are checked against the reader the replayed dispatch reached for the same labels
(``reader-labels``): the handler in the replay's ``legacy`` column, mapped through the hand-written
``HANDLER_TIER_KIND`` table, never through the registry code under test. Where such a reader exists its value is
binding for those two columns, main-indexed cells included; no other reason can accept a different value.

    python -m tests.unit.config.file_types.delta_rules PINNED REPLAY

writes ``allowed_deltas.json`` from a replay (``gen_pinned_decisions --replay``), and fails on any
change no rule explains.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ALLOWED_DELTAS_FILE = Path(__file__).with_name("allowed_deltas.json")

REASONS: dict[str, str] = {
    "new-type": "msg, eml, odt, rtf, xlsm, docm, dotx, potx and pptm are indexable where main read nothing: gate, "
          "route, parse format, tier and kind",
    "any-spelling": "extensions and mime types match in any case, with a leading dot or mime parameters; the "
          "decision is the one main made for the plain spelling",
    "alias-spelling": "every spelling of an indexable type's mime routes as its canonical spelling does",
    "htm-route": "htm takes the HTML route where main's dispatch refused it (htm with no routed mime)",
    "code-extension": "FILE records take pyi, mts, cts, scala, groovy, gradle and lua by extension (code parser)",
    "log-cfg": ".log and .cfg are indexable as capped plain text where main refused them (octet-stream, "
          "no mime, a CODE_FILE); stored as text/plain they keep main's full-text path",
    "xlsm-mime": "the macro-enabled workbook mime alone (no extension) names xlsm and is read as a workbook",
    "pptm-mime": "the macro-enabled deck mime, in any spelling and with no .pptm extension, is indexable and read "
          "as PPTX (python-pptx opens it as it is) where main refused it or raised",
    "name-fallback": "a FILE with no extension of its own whose mime names nothing (none, octet-stream, unknown) is "
          "read by its name's extension where main's dispatch raised; every such pinned cell is one the gate refuses",
    "filter-options": "the sync filter offers the new types; log moves from exclude-only to offered",
    "bounded-token-cost": "a .log/.cfg main read (as text, code or JSON) is indexed as at most "
                          "TEXT_LOG_MAX_BYTES of text and refused over TEXT_LOG_HARD_LIMIT_BYTES",
    "reader-labels": "the tier and kind are those of the reader the labels select: the handler the replayed dispatch "
                     "reached for these labels, by HANDLER_TIER_KIND (a SQL table is light, a CSV sent as "
                     "application/vnd.ms-excel is read as XLS)",
    "package-not-text": "a FILE stored as text/plain whose bytes are a package (msg, odt, rtf, xlsm, docm, dotx, "
           "potx, pptm) is read as that package, not as text (listed cell by cell below)",
    "markdown-extension": ".markdown is Markdown's other name: an extension of the md type, so the lists that name its "
                          "extensions and previews gain it",
    "log-cfg-over-tabular-mime": "a .log or .cfg a source labels text/csv or text/tab-separated-values is read as "
                                 "capped plain text, not as a table (listed cell by cell below)",
    "sheets-reconciled": "csv, tsv, xlsx and xls are reconciled block by block: an update keeps the record's copy and "
                         "diffs it, so it no longer replaces the whole record (clears_embeddings_first is false)",
    "raster-images": "gif, bmp and tiff (tif) are read by the image route where main stored them unread: the gate "
                     "takes them, the dispatch reaches process_image, the parse format is the type's own, and the "
                     "mime names the type's extension",
    "symbols-languages": "sql, pl, pm, ml, mli, adb, ads and zsh have a grammar (CG32 S2): the gate takes them by "
                         "extension and the dispatch reads them as code (process_code_document, parse format code), "
                         "where main read them as text or refused them; sh and bash, and the shell mimes, have the "
                         "code format as the Python mime has, where main's was txt",
    "refused-before-dedup": "a CODE_FILE the code route refuses by its name (a .lock file) is refused where the twin would be "
                            "chosen, with the same status and reason the processor writes: the dispatch no longer hands it to "
                            "the code reader (legacy '-' for 'process_code_document'; the gate already refused it)",
}

# The lists a reason changes; each list test checks the change is only that.
GLOBAL_REASONS: dict[str, str] = {
    "ExtensionTypes": "new-type", "MimeTypes": "new-type",
    "EXCLUDABLE_FILE_EXTENSIONS": "filter-options", "file_extension_filter": "filter-options", "libreoffice_probe_inputs": "new-type",
    "FILE_MIME_TYPES": "markdown-extension, raster-images", "github.PREVIEW_RENDERABLE_EXTENSIONS": "markdown-extension",
    "gitlab.PREVIEW_RENDERABLE_EXTENSIONS": "markdown-extension",
    "RECONCILIATION_ENABLED_EXTENSIONS": "sheets-reconciled", "RECONCILIATION_ENABLED_MIME_TYPES": "sheets-reconciled",
    "WEB_FILE_TYPES": "raster-images",
}

# The only cells main already indexed (gate ok, a handler reached) whose decision may change, each
# reviewed: the raw package bytes main read as Markdown text, and the logs and configs main read as tables.
# Any other such cell changing fails.
EXISTING_CELL_EXCEPTIONS: dict[str, str] = {
    **{
        json.dumps([ext, "text/plain", f"file.{ext}", "FILE"]): "package-not-text"
        for ext in ("msg", "odt", "rtf", "xlsm", "docm", "dotx", "potx", "pptm")
    },
    **{
        json.dumps([ext, mime, f"file.{ext}", "FILE"]): "log-cfg-over-tabular-mime"
        for ext in ("log", "cfg") for mime in ("text/csv", "text/tab-separated-values")
    },
}

NEW_TYPES = frozenset({"msg", "eml", "odt", "rtf", "xlsm", "log", "cfg", "docm", "dotx", "potx", "pptm"})
NEW_MIMES = frozenset({
    "application/vnd.ms-outlook", "message/rfc822", "application/vnd.oasis.opendocument.text", "application/rtf",
    "text/rtf", "application/x-rtf", "application/vnd.ms-excel.sheet.macroenabled.12",
    "application/vnd.ms-word.document.macroenabled.12",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.template",
    "application/vnd.openxmlformats-officedocument.presentationml.template",
})
_XLSM_MIME = "application/vnd.ms-excel.sheet.macroenabled.12"
_PPTM_MIME = "application/vnd.ms-powerpoint.presentation.macroenabled.12"
_PPTM_COLUMNS = frozenset({"gate", "legacy", "parse_format", "kind"})
RASTER_EXTENSIONS = {"gif": "gif", "bmp": "bmp", "tif": "tiff", "tiff": "tiff"}  # extension -> parse format
RASTER_MIMES = {"image/gif": "gif", "image/bmp": "bmp", "image/tiff": "tiff"}  # mime -> parse format and hint


def raster_extension_mime(extension: object) -> str | None:
    """The mime a raster image's extension now maps to (FILE_MIME_TYPES, reason raster-images), else None."""
    if not isinstance(extension, str):
        return None
    fmt = RASTER_EXTENSIONS.get(extension.strip().lstrip(".").lower())
    return f"image/{fmt}" if fmt else None
CODE_GRAMMARS = frozenset({"pyi", "mts", "cts", "scala", "groovy", "gradle", "lua"})
SYMBOLS_GRAMMARS = frozenset({"sql", "pl", "pm", "ml", "mli", "adb", "ads", "zsh", "sh", "bash"})
_SHELL_MIMES = frozenset({"application/x-sh", "text/x-sh", "text/x-shellscript"})
# The one value each column may move to for a symbols-language row (reason symbols-languages).
_SYMBOLS_VALUES = {"gate": "ok", "legacy": "process_code_document", "parse_format": "code", "is_code_file": True}

COLUMNS = ("extension", "mime", "name", "record_type", "gate", "legacy", "parse_format",
           "tier", "kind", "password_check", "is_code_file", "clears_embeddings_first")


def _ext(value: object) -> object:
    return value.lower().lstrip(".") if isinstance(value, str) else value


def _mime(value: object) -> object:
    return value.split(";")[0].strip().lower() if isinstance(value, str) else value


def _name_for(ext: object) -> str:
    return f"file.{ext.lstrip('.')}" if isinstance(ext, str) and ext.lstrip(".") else "file"


def _key(row: list[Any]) -> str:
    return json.dumps(list(row[:4]), sort_keys=True)


def _canonical_spelling(mime: str) -> str | None:
    """The first spelling of the indexable type a mime spells, when it is another spelling."""
    from app.config import file_types

    ft = file_types._ROUTED_MIMES.get(mime)
    if ft is None or not ft.mimes or ft.mimes[0].lower() == mime:
        return None
    return ft.mimes[0]


# What each in-process parser is admitted as, written out by hand so the rule never asks the code it checks. None: the
# parser has no tier or kind of its own (an image has no kind, epub neither), and main's value stands.
HANDLER_TIER_KIND: dict[str, tuple[str | None, str | None]] = {
    "_dispatch_pdf_binary": ("heavy", "pdf"),
    "process_docx_document": ("heavy", "docling_docx"),
    "process_doc_document": ("heavy", "docling_docx"),
    "process_pptx_document": ("heavy", "docling_docx"),
    "process_ppt_document": ("heavy", "docling_docx"),
    "process_libreoffice_document": ("heavy", "docling_docx"),
    "process_excel_document": ("heavy", "excel_load"),
    "process_xls_document": ("heavy", "excel_load"),
    "process_image": ("heavy", None),
    "process_epub_document": (None, None),
    "process_delimited_document": ("light", "csv"),
    "process_txt_document": ("light", "text"),
    "process_md_document": ("light", "text"),
    "process_mdx_document": ("light", "text"),
    "process_html_document": ("light", "text"),
    "process_structured_document": ("light", "text"),
    "process_sql_structured_data": ("light", "text"),
    "process_plain_text_document": ("light", "text"),
    "process_msg_document": ("light", "text"),
    "process_gmail_message": ("light", "text"),
    "process_code_document": ("light", "code"),
    "process_blocks": ("light", None),
}
# Rows whose tier or kind may differ from their reader's, each reviewed (none so far).
ORACLE_EXCEPTIONS: dict[str, str] = {}
_TIER, _KIND = COLUMNS.index("tier"), COLUMNS.index("kind")


def _labels_decide(row: list[Any]) -> bool:
    """A FILE row whose reader its labels alone chose: the name is the default one, or the mime names something."""
    from app.config import file_types

    ext, mime, name, record_type = row[:4]
    return (
        record_type == "FILE" and all(v is None or isinstance(v, str) for v in (ext, mime))
        and (name == _name_for(ext) or not file_types._names_nothing(mime))
    )


def _readers(pinned_rows: list[list[Any]], replayed_rows: list[list[Any]]) -> dict[str, dict[int, object]]:
    """Per labels, the tier and kind of the handler the replayed dispatch reached for a FILE row they decide."""
    found: dict[str, dict[int, object]] = {}
    legacy = COLUMNS.index("legacy")
    for pinned, replayed in zip(pinned_rows, replayed_rows, strict=True):
        handler = replayed[legacy]
        if not _labels_decide(pinned) or not isinstance(handler, str) or handler not in HANDLER_TIER_KIND:
            if _labels_decide(pinned) and isinstance(handler, str) and "!" not in handler and handler != "-":
                raise AssertionError(f"{handler} is not in HANDLER_TIER_KIND: add the parser by hand")
            continue
        tier, kind = HANDLER_TIER_KIND[handler]
        expected = {_TIER: tier or pinned[_TIER], _KIND: kind or pinned[_KIND]}
        key = json.dumps(pinned[:2])
        if found.setdefault(key, expected) != expected:
            raise AssertionError(f"two readers for the labels {key}")
    return found


class Oracle:
    """The decisions pinned on main, looked up by their inputs; with *replayed* (the replay's rows, in pinned order),
    also the reader each pair of labels selects."""

    def __init__(self, pinned: dict[str, Any], replayed: list[list[Any]] | None = None) -> None:
        self.rows = {json.dumps(r[:4]): r for r in pinned["rows"]}
        self.mimes = dict(pinned["mimes"])
        self.readers = _readers(pinned["rows"], replayed) if replayed is not None else {}

    def reader_value(self, row: list[Any], column: str) -> tuple[bool, object]:
        """``(True, value)`` when the labels' reader decides *column* (tier or kind), else ``(False, None)``."""
        found = self.readers.get(json.dumps(row[:2])) if column in ("tier", "kind") else None
        return (True, found[COLUMNS.index(column)]) if found is not None else (False, None)

    def row(self, ext: object, mime: object, name: str, record_type: str) -> list[Any] | None:
        for candidate in (name, _name_for(ext)):
            found = self.rows.get(json.dumps([ext, mime, candidate, record_type]))
            if found is not None:
                return found
        return None


# The names of the reviewed cells of ``refused-before-dedup``, written by hand: the rule checks the production name skip, so it
# must not ask it. A name is added here by a reviewer, with its cell, never by what production refuses.
REFUSED_BEFORE_DEDUP_NAMES = frozenset({"file.lock"})


def _refused_before_dedup(row: list[Any]) -> bool:
    """A CODE_FILE main's gate refused, whose dispatch handed it to the code reader, by a name the code route refuses.

    Only a cell the gate already refused (never one main indexed), and only the reviewed names."""
    return (
        row[3] == "CODE_FILE" and row[5] == "process_code_document" and not main_indexed(row)
        and str(row[4]).startswith("FILE_TYPE_NOT_SUPPORTED") and row[2] in REFUSED_BEFORE_DEDUP_NAMES
    )


def main_indexed(row: list[Any]) -> bool:
    """Whether main read this cell: its gate let it through and its dispatch reached a parser."""
    return row[4] == "ok" and not str(row[5]).startswith("!")


def _read_by_its_name(row: list[Any], name_ext: str | None, new: object) -> bool:
    """A cell main's gate refused and its dispatch raised for, now read by the parser of its name's type."""
    from app.config import file_types
    from tests.unit.config.file_types.test_registry_invariants import _ROUTE_HANDLER

    ext, mime, _, record_type = row[:4]
    named = file_types.by_extension(name_ext) if name_ext else None
    return (
        record_type == "FILE" and ext in (None, "", "unknown") and row[4] != "ok"
        and row[5] == "!UnsupportedFormatError" and file_types._names_nothing(mime)
        and named is not None and named.route is not None and new == _ROUTE_HANDLER.get(named.route)
    )


# The spellings a spreadsheet update is reconciled by, exactly as ``clears_embeddings_first`` matches them.
_SHEET_EXTENSIONS = frozenset({"csv", "tsv", "xlsx", "xls"})
_SHEET_MIMES = frozenset({
    "text/csv", "text/tab-separated-values", "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
})


def classify_cell(oracle: Oracle, row: list[Any], column: str, new: object) -> str | None:
    """The reason a row's *column* may now read *new*, or None when no reviewed reason covers it."""
    if column == "clears_embeddings_first" and new is False and (row[0] in _SHEET_EXTENSIONS or row[1] in _SHEET_MIMES):
        return "sheets-reconciled"
    if column == "legacy" and new == "-" and _refused_before_dedup(row):
        return "refused-before-dedup"
    decided, expected = oracle.reader_value(row, column)
    if decided:
        # Binding: no other reason may accept a tier or kind the labels' reader does not have.
        return "reader-labels" if new == expected else ORACLE_EXCEPTIONS.get(_key(row))
    ext, mime, name, record_type = row[:4]
    e, m = _ext(ext), _mime(mime)
    name_ext = name.rsplit(".", 1)[-1].lower() if "." in name else None
    if e in SYMBOLS_GRAMMARS or (name_ext in SYMBOLS_GRAMMARS and (record_type == "CODE_FILE" or e in (None, "", "unknown"))):
        # Main read these as text (an indexed cell too): now as code, and only as code.
        return "symbols-languages" if column in _SYMBOLS_VALUES and new == _SYMBOLS_VALUES[column] else None
    if m in _SHELL_MIMES and column == "parse_format":
        return "symbols-languages" if new == "code" else None
    if main_indexed(row):
        return EXISTING_CELL_EXCEPTIONS.get(json.dumps(list(row[:4])))
    i = COLUMNS.index(column)
    if e in RASTER_EXTENSIONS or m in RASTER_MIMES:
        fmt = RASTER_EXTENSIONS.get(e) or RASTER_MIMES.get(m)  # type: ignore[call-overload]
        want = {"gate": "ok", "legacy": "process_image", "parse_format": fmt}.get(column, new)
        return "raster-images" if new == want else None
    if e in NEW_TYPES or m in NEW_MIMES or (
        name_ext in NEW_TYPES and (record_type == "CODE_FILE" or e in (None, "", "unknown"))
    ):
        decided_by = e if e in NEW_TYPES else name_ext if name_ext in NEW_TYPES else None
        if m == _XLSM_MIME and decided_by is None:
            return "xlsm-mime" if e in (None, "", "unknown") else None
        return "log-cfg" if decided_by in ("log", "cfg") else "new-type"
    if m == _PPTM_MIME or e == "pptm":
        return "pptm-mime" if column in _PPTM_COLUMNS else None
    if column == "legacy" and _read_by_its_name(row, name_ext, new):
        return "name-fallback"
    if e in CODE_GRAMMARS or (record_type == "CODE_FILE" and name_ext in CODE_GRAMMARS):
        return "code-extension" if column == "gate" else None
    if e == "htm":
        if column == "gate" or (column == "legacy" and row[5] == "!UnsupportedFormatError"):
            return "htm-route"
        return None
    plain = oracle.row(e if isinstance(ext, str) else ext, m if isinstance(mime, str) else mime, name, record_type)
    if plain is not None and plain is not oracle.rows.get(json.dumps(row[:4])) and plain[i] == new:
        return "any-spelling"
    canonical = _canonical_spelling(m) if isinstance(m, str) else None
    if canonical is not None:
        spelled = oracle.row(e if isinstance(ext, str) else ext, canonical, name, record_type)
        if spelled is None or spelled[i] == new:
            return "alias-spelling"
    return None


def classify_mime(oracle: Oracle, mime: str | None, new: object) -> str | None:
    m = _mime(mime)
    if m == _XLSM_MIME:
        return "xlsm-mime"
    if m in NEW_MIMES:
        return "new-type"
    if m in RASTER_MIMES:
        return "raster-images" if new == RASTER_MIMES[m] else None
    if isinstance(m, str) and m != mime and oracle.mimes.get(m) == new:
        return "any-spelling"
    return None


def gate_over_limit(row: list[Any]) -> str | None:
    """The live gate's refusal for *row* at one byte over the text hard limit."""
    from app.config import file_types

    ext, mime, name, record_type = row[:4]
    is_code_file = record_type == "CODE_FILE"
    code_ext = name.rsplit(".", 1)[-1].lower() if is_code_file and "." in name else None
    return file_types.gate_decision(
        mime=mime, extension=ext, record_name=name, is_code_file=is_code_file, code_file_extension=code_ext,
        size_bytes=file_types.TEXT_LOG_HARD_LIMIT_BYTES + 1,
    ).refusal


def bounded_text_row(row: list[Any]) -> bool:
    """Whether the row names a .log/.cfg: its extension, or for a CODE_FILE (or a record with no
    extension) its name's."""
    ext, _mime, name, record_type = row[:4]
    e = _ext(ext)
    name_ext = name.rsplit(".", 1)[-1].lower() if "." in name else None
    return e in ("log", "cfg") or (
        name_ext in ("log", "cfg") and (record_type == "CODE_FILE" or e in (None, "", "unknown"))
    )


def size_rows(pinned: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Cells main read whatever their size that the size rules now bound, each with its reason."""
    rows = {}
    for row in pinned["rows"]:
        if not main_indexed(row) or not all(v is None or isinstance(v, str) for v in row[:2]):
            continue
        if gate_over_limit(row) == "too_large":
            rows[_key(row)] = {"why": "bounded-token-cost", "over_hard_limit": "too_large"}
    return rows


def build(pinned: dict[str, Any], replay: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    oracle = Oracle(pinned, replayed=replay["rows"])
    rows: dict[str, dict[str, Any]] = {}
    unexplained: list[str] = []
    for old, new in zip(pinned["rows"], replay["rows"], strict=True):
        for column, a, b in zip(COLUMNS, old, new, strict=True):
            if a == b:
                continue
            why = classify_cell(oracle, old, column, b)
            if why is None:
                unexplained.append(f"{tuple(old[:4])} {column}: {a!r} -> {b!r}")
                continue
            entry = rows.setdefault(_key(old), {"why": []})
            entry[column] = b
            if why not in entry["why"]:
                entry["why"].append(why)
    mimes: dict[str, dict[str, Any]] = {}
    for (mime, a), (_, b) in zip(pinned["mimes"], replay["mimes"], strict=True):
        if a != b:
            why = classify_mime(oracle, mime, b)
            if why is None:
                unexplained.append(f"mime {mime!r}: {a!r} -> {b!r}")
            else:
                mimes[mime] = {"why": why, "extension": b}
    unexplained.extend(
        f"{section} changed" for section in ("extensions", "docling_names") if pinned[section] != replay[section]
    )
    changed = {k: v for k, v in replay["globals"].items() if pinned["globals"].get(k) != v}
    unexplained.extend(f"list {k} changed" for k in changed if k not in GLOBAL_REASONS)
    sizes = size_rows(pinned)
    unexplained.extend(
        f"{key}: size-bounded but not a .log/.cfg"
        for key in sizes if not bounded_text_row(json.loads(key))
    )
    return {"rows": rows, "mimes": mimes, "sizes": sizes, "globals": changed}, unexplained


def dump(deltas: dict[str, Any]) -> str:
    """One entry per line, so a reviewed delta reads as a one-line diff."""
    lines = ["{"]
    for section in ("rows", "mimes", "sizes"):
        items = sorted(deltas[section].items())
        lines.append(f'  "{section}": {{')
        lines.extend(
            f"    {json.dumps(k)}: {json.dumps(v, sort_keys=True)}{',' if i < len(items) - 1 else ''}"
            for i, (k, v) in enumerate(items)
        )
        lines.append("  },")
    lines.append(f'  "globals": {json.dumps(deltas["globals"], indent=2, sort_keys=True)}')
    lines.append("}")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    pinned, replay = (json.loads(Path(p).read_text()) for p in argv)
    deltas, unexplained = build(pinned, replay)
    if unexplained:
        print(f"{len(unexplained)} changes no reviewed reason covers:", *unexplained[:50], sep="\n  ")
        return 1
    ALLOWED_DELTAS_FILE.write_text(dump(deltas))
    print(f"wrote {len(deltas['rows'])} rows, {len(deltas['mimes'])} mimes, "
          f"{len(deltas['globals'])} lists to {ALLOWED_DELTAS_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

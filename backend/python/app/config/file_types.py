"""The one table of file types PipesHub knows, and every list derived from it.

Each consumer that decides something from an extension or a mime type (the indexing gate, the
parsing-service format key, the parse tiers and kinds, the mime-to-extension hints, the password
check, the Docling file name, the sync filter, the Node upload table) reads a list derived here
instead of keeping its own copy.

The module imports nothing from the app but ``app.edition``, which imports nothing, so any service can
import it; ``arangodb`` re-exports from it. ``python -m app.config.file_types --emit node`` writes the Node upload table.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, NamedTuple

from app.edition import extra_file_types

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

REGISTRY_VERSION: Final = 9
# An extension an existing type gained after it was first indexable, with the version that did: the re-queue runs
# again for it so a record the gate refused before is taken back, with no change to the type's own routing.
EXTENSION_ADDED_IN: Final = {
    "markdown": 5,
    # The line-based source types a repository reads as line spans: refused before, taken whole now.
    **dict.fromkeys(("m", "mm", "gn", "gni", "mojom", "test-mojom", "idl", "webidl", "pdl", "grdp"), 5),
    # A signed envelope: refused before, now judged as the file it holds (`inside_envelope`).
    "p7m": 6,
    # Cython, read with the Python grammar.
    **dict.fromkeys(("pyx", "pxd"), 7),
}
TEXT_PLAIN_MIME: Final = "text/plain"
LINE_SPAN_SERVICE_EXTENSION: Final = "code_lines"

Tier = Literal["heavy", "light"]
MimeRole = Literal["gate", "parse", "tier", "kind", "ext_hint", "code", "reconcile", "ooxml"]


class Route(StrEnum):
    """The legacy (in-process) dispatch branch a type is parsed by."""

    GOOGLE_SLIDES = "google_slides"
    GOOGLE_DOCS = "google_docs"
    GOOGLE_SHEETS = "google_sheets"
    GMAIL = "gmail"
    BLOCKS = "blocks"
    PDF = "pdf"
    EPUB = "epub"
    DOCX = "docx"
    DOC = "doc"
    XLSX = "xlsx"
    XLS = "xls"
    CSV = "csv"
    TSV = "tsv"
    HTML = "html"
    PPTX = "pptx"
    PPT = "ppt"
    MD = "md"
    MDX = "mdx"
    TXT = "txt"
    SQL_TABLE = "sql_table"
    SQL_VIEW = "sql_view"
    JSON = "json"
    YAML = "yaml"
    IMAGE = "image"
    CODE = "code"
    LIBREOFFICE_DOCX = "libreoffice_docx"
    MSG = "msg"
    EML = "eml"
    PLAIN_TEXT = "plain_text"


class Prep(StrEnum):
    """What the indexer does to a file's bytes before either pipeline parses them."""

    NONE = "none"
    OOXML_WORD = "ooxml_word"  # macro-enabled or template Word package, rewritten as a plain .docx
    OOXML_SLIDES = "ooxml_slides"  # PowerPoint template, rewritten as a plain .pptx
    CAPPED_TEXT = "capped_text"  # text kept to its head and tail, decoded to UTF-8


class FilterRole(StrEnum):
    OFFER = "offer"  # offered by the extension filter; the FILE gate accepts the extension
    OFFER_LEGACY = "offer_legacy"  # offered, but the FILE gate refuses the extension
    EXCLUDE_ONLY = "exclude_only"  # not indexable; offered so it can be excluded
    OFFER_REPOSITORY = "offer_repository"  # offered only by a repository connector's extension filter; read as text when filed as code
    HIDDEN = "hidden"


@dataclass(frozen=True, slots=True, kw_only=True)
class FileType:
    key: str
    format: str | None = None  # parsing-service format key, for the extensions and the "parse" mimes
    extensions: tuple[str, ...] = ()  # lower case, no dot
    mimes: tuple[str, ...] = ()  # every spelling this type owns; [0] is canonical
    alias_mime: str | None = None  # stored as another type's mime (owns none of its own)
    ext_indexable: bool = False  # the FILE gate accepts the extension
    mime_indexable: bool = False  # the FILE gate accepts its "gate" mimes
    tier: Tier | None = None  # parse tier by extension
    mime_tier: Tier | None = None  # parse tier by its "tier" mimes
    kind: str | None = None  # parse kind by extension
    mime_kind: str | None = None  # parse kind by its "kind" mimes
    route: Route | None = None
    repo_code: bool = False  # a repository blob with this extension is a CODE_FILE
    grammar: bool = False  # the extension alone sends a record to the code parser
    filter: FilterRole = FilterRole.HIDDEN
    reconcile: bool = False  # an update is reconciled block by block (by extension)
    ooxml_container: bool = False  # its encrypted form is a CFBF EncryptedPackage
    libreoffice_from: str | None = None  # converted by LibreOffice from this input format
    docling_name_ext: str | None = None  # suffix of the name the file is handed to Docling under
    legacy_parser: bool = False  # the in-process parser set has one for it
    file_mime_map: bool = False  # in FILE_MIME_TYPES (ext -> mime for connectors)
    upload: bool = False  # in the Node upload table
    upload_mime: str | None = None  # Node's value when it is not the canonical mime
    preview: bool = False  # repository connectors render it as a document preview
    internal: bool = False  # a PipesHub type, not a file extension a user has
    prep: Prep = Prep.NONE
    ext_wins: bool = False  # the extension decides over any mime, text/plain included
    odf_container: bool = False  # its encrypted form is a zip whose manifest lists encryption data
    blocks_like: str | None = None  # the extension its blocks are cited as (sheet rows, pages)
    # The language a repository file with this extension is read as by line spans when no tree-sitter
    # grammar exists for it: a CODE_FILE the code tools can open, with no symbols.
    code_language: str | None = None
    # A connector that decides by extension stores it as text/plain, whatever an OS mime table guesses.
    plain_text: bool = False
    since: int = 1  # the REGISTRY_VERSION that made it indexable
    route_since: int = 1  # the REGISTRY_VERSION that gave its extension a dispatch branch
    # A FILE stored as text/plain is read as this type, not as text: what was read as text before
    # was the package's raw bytes. False for log/cfg/eml, which stay on the text path they had.
    wins_over_text_plain: bool = False
    # Checked for a password by its extension or mime wherever it is routed. Off for dotx/potx,
    # which are checked only when read as themselves, so a cell read as another type stays as it was.
    password_check_by_name: bool = True
    # A chat message takes it as an attachment of up to this many bytes. The chat types not yet
    # here (PDF, DOCX, XLSX, CSV, text, images) keep their own lists until they move.
    chat_max_bytes: int | None = None
    # A repository file of this type read as its own lines is packed by line in the vector store (``source_text``):
    # data, where per-line points cost ~1 GB a repository. Prose-like markup keeps a point per line for exact lookups.
    packs_source_lines: bool = False
    # A signed wrapper around another file (CAdES .p7m). It is no type of its own to the gate or the dispatch: both
    # judge the file it holds, which the rest of its name names (`inside_envelope`).
    envelope: bool = False
    # Writes the file as the Markdown it is read as: set only on a build's own types (``EXTRA_TYPES``).
    to_markdown: Callable[[bytes], str] | None = None

    @property
    def indexable(self) -> bool:
        return self.ext_indexable or self.mime_indexable

    @property
    def canonical_mime(self) -> str | None:
        return self.mimes[0] if self.mimes else self.alias_mime


_DOCX_BASE = "application/vnd.openxmlformats-officedocument.wordprocessingml"
_PPTX_BASE = "application/vnd.openxmlformats-officedocument.presentationml"
_DOCX = f"{_DOCX_BASE}.document"
_PPTX = f"{_PPTX_BASE}.presentation"
_DOCM = "application/vnd.ms-word.document.macroEnabled.12"
_XLSM = "application/vnd.ms-excel.sheet.macroEnabled.12"
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_OCTET = "application/octet-stream"
_MIB = 1024 * 1024


def _roles(*names: MimeRole) -> frozenset[MimeRole]:
    return frozenset(names)


_ALL = _roles("gate", "parse", "tier", "kind", "ext_hint")
_GPT_X = _roles("gate", "parse", "tier", "ext_hint")
_GPC = _roles("gate", "parse", "code")
_GPR = _roles("gate", "parse", "reconcile")
_GPTK = _roles("gate", "parse", "tier", "kind")
_HINT = _roles("ext_hint")
_PARSE = _roles("parse")
_OOXML = _roles("ooxml")

# Which consumers recognise each mime spelling, exactly as each of them matches it: most match the
# spelling as given (case and parameters included), so a spelling one consumer knows may be unknown
# to another. Removing a role changes what that consumer accepts.
_MIME_ROLES: dict[str, frozenset[MimeRole]] = {
    "application/pdf": _ALL | _roles("reconcile"),
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": _ALL | _roles("reconcile", "ooxml"),
    "application/msword": _ALL | _roles("reconcile"),
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": _ALL | _roles("ooxml"),
    "application/vnd.ms-powerpoint": _ALL,
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": _ALL | _roles("reconcile", "ooxml"),
    "application/vnd.ms-excel": _ALL | _roles("reconcile"),
    "text/csv": _ALL | _roles("reconcile"),
    "text/tab-separated-values": _ALL | _roles("reconcile"),
    "text/plain": _ALL | _roles("reconcile"),
    "text/markdown": _ALL,
    "text/mdx": _ALL,
    "text/html": _ALL | _roles("reconcile"),
    "image/png": _GPT_X,
    "image/jpeg": _GPT_X,
    "image/jpg": _roles("gate", "parse", "ext_hint"),
    "image/webp": _GPT_X,
    "image/svg+xml": _GPT_X,
    "image/gif": _GPT_X,
    "image/bmp": _GPT_X,
    "image/tiff": _GPT_X,
    "image/heic": _PARSE,
    "image/heif": _PARSE,
    "application/epub+zip": _roles("gate", "parse"),
    "application/vnd.sql.table": _GPR,
    "application/vnd.sql.view": _GPR,
    "application/sql_table": _PARSE,
    "application/sql_view": _PARSE,
    "application/blocks": _roles("gate", "parse", "tier", "reconcile"),
    "application/json": _GPTK,
    "application/yaml": _GPTK,
    "application/x-yaml": _GPTK,
    "text/yaml": _PARSE,
    "text/gmail_content": _GPT_X,
    "application/vnd.google-apps.gmail": _PARSE,
    "application/vnd.google-apps.document": _GPR,
    "application/vnd.google-apps.presentation": _GPR,
    "application/vnd.google-apps.spreadsheet": _GPR,
    "text/x-python": _GPC,
    "text/x-python-script": _GPC,
    "text/x-script.python": _GPC,
    "text/x-java-source": _GPC,
    "text/x-c": _GPC,
    "text/x-csrc": _PARSE,
    "text/x-c++": _GPC,
    "text/x-c++src": _PARSE,
    "text/x-php": _GPC,
    "application/javascript": _GPC,
    "text/javascript": _GPC,
    "application/typescript": _GPC,
    "text/x-csharp": _GPC,
    "text/x-go": _GPC,
    "text/x-rust": _GPC,
    "text/x-ruby": _GPC,
    "text/x-swift": _GPC,
    "text/x-kotlin": _GPC,
    "application/dart": _GPC,
    "application/x-sh": _GPC,
    "text/x-sh": _GPC,
    "text/x-shellscript": _GPC,
    "text/x-scala": _PARSE,
    "text/x-lua": _PARSE,
    "text/x-groovy": _PARSE,
    "text/css": _PARSE,
    **dict.fromkeys((
        "application/x-pdf", "application/acrobat", "application/vnd.pdf", "text/pdf", "text/x-pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document+xml",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation+xml",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet+xml",
        "application/x-msword", "application/doc", "application/x-doc", "zz-application/zz-winassoc-doc",
        "application/x-mspowerpoint", "application/powerpoint", "application/x-ppt",
        "zz-application/zz-winassoc-ppt",
        "application/x-msexcel", "application/x-excel", "application/excel", "application/xls",
        "application/x-xls", "zz-application/zz-winassoc-xls",
        "application/csv", "text/comma-separated-values", "text/x-comma-separated-values", "text/x-csv",
        "text/tsv", "application/tsv",
        "text/x-text", "text/txt", "application/text", "application/txt",
        "text/x-markdown", "text/x-md", "application/markdown", "application/x-markdown",
        "text/x-mdx", "application/mdx", "application/x-mdx",
        "application/xhtml+xml", "application/xhtml", "text/xhtml", "application/html",
        "image/x-png", "application/png", "application/x-png", "image/vnd.mozilla.apng",
        "image/x-jpeg", "image/x-jpg", "image/pjpeg",
        "image/x-webp",
        "image/svg", "application/svg+xml", "text/xml-svg", "application/xml-svg",
    ), _HINT),
    _DOCM: _ALL | _roles("ooxml"),
    _XLSM: _ALL | _roles("ooxml"),
    f"{_DOCX_BASE}.template": _ALL,
    f"{_PPTX_BASE}.template": _ALL,
    "application/vnd.ms-outlook": _ALL,
    "message/rfc822": _ALL,
    "application/vnd.oasis.opendocument.text": _ALL,
    "application/rtf": _ALL,
    "text/rtf": _ALL,
    "application/x-rtf": _ALL,
    "text/x-log": _ALL,
    "text/x-cfg": _ALL,
    "application/vnd.ms-powerpoint.presentation.macroEnabled.12": _roles("gate", "parse", "tier", "kind", "ooxml"),
}

# Mime -> extension hints that are not the owning type's first extension, keyed exactly as the
# hint lookup matches them (with parameters, in mixed case). The macro-enabled workbook and deck
# map to xls and ppt; records stored with those hints rely on them.
_EXT_HINT_OVERRIDES: dict[str, str] = {
    "image/jpeg": "jpeg",
    "image/x-jpeg": "jpeg",
    "image/pjpeg": "jpeg",
    "image/jpeg; charset=binary": "jpeg",
    "image/jpg; charset=binary": "jpg",
    "image/png; charset=binary": "png",
    "image/svg+xml; charset=utf-8": "svg",
    "application/msword; charset=utf-8": "doc",
    "application/x-msword; charset=utf-8": "doc",
    "application/vnd.ms-excel; charset=utf-8": "xls",
    "application/csv; charset=utf-8": "csv",
    "text/csv; charset=utf-8": "csv",
    "text/csv; charset=us-ascii": "csv",
    "text/tab-separated-values; charset=utf-8": "tsv",
    "text/tsv; charset=utf-8": "tsv",
    "application/vnd.ms-powerpoint.presentation.macroEnabled.12": "ppt",
    "application/vnd.ms-powerpoint; charset=utf-8": "ppt",
    "text/mdx; charset=utf-8": "mdx",
    "text/plain; charset=utf-8": "txt",
    "text/plain; charset=us-ascii": "txt",
    "text/plain; charset=iso-8859-1": "txt",
    "text/plain; charset=windows-1252": "txt",
    "text/plain; charset=ascii": "txt",
    "text/html; charset=utf-8": "html",
    "text/html; charset=us-ascii": "html",
    "text/html; charset=iso-8859-1": "html",
    "text/html; charset=windows-1252": "html",
    "text/html; charset=ascii": "html",
    "text/markdown; charset=utf-8": "md",
    "text/markdown; charset=us-ascii": "md",
    "text/gmail_content": "html",
}


class RequeueScope(NamedTuple):
    """What a re-queue from an older registry version looks at: the records the gate judges by an extension an existing
    type gained since, and the records it reads as a type made indexable or routed since (by extension or by mime). A
    refused record of any other type is as it was, and stays so."""

    extensions: frozenset[str]
    type_keys: frozenset[str]

    def covers(self, judged_extension: object, type_key: str | None) -> bool:
        return str(judged_extension or "").lstrip(".").lower() in self.extensions or type_key in self.type_keys


def requeue_scope_since(version: int) -> RequeueScope:
    """The ``RequeueScope`` of a re-queue from registry *version*."""
    return RequeueScope(
        extensions=frozenset(ext for ext, added in EXTENSION_ADDED_IN.items() if added > version),
        type_keys=frozenset(ft.key for ft in FILE_TYPES if max(ft.since, ft.route_since) > version),
    )


def _offer(**kw: object) -> FileType:
    """An indexable type the extension filter offers."""
    return FileType(**{"ext_indexable": True, "filter": FilterRole.OFFER, "preview": True, **kw})  # type: ignore[arg-type]


def _code(key: str, mimes: tuple[str, ...] = (), *, extensions: tuple[str, ...] | None = None,
          fmt: str = "code") -> FileType:
    """A source file the gate takes by extension and the code parser reads."""
    return _offer(
        key=key, format=fmt, extensions=extensions or (key,), mimes=mimes,
        mime_indexable=bool(mimes), tier="light", kind="code", route=Route.CODE,
        repo_code=True, grammar=True, upload=True,
    )


def _grammar(key: str, mimes: tuple[str, ...] = (), *, repo_code: bool = True,
             extensions: tuple[str, ...] | None = None) -> FileType:
    """A grammar the code parser has; the gate takes it by extension only."""
    return _offer(
        key=key, format="code", extensions=extensions or (key,), mimes=mimes, grammar=True, repo_code=repo_code,
        route=Route.CODE, since=2,
    )


def _new(**kw: object) -> FileType:
    """A type the extension decides, whatever mime a connector stored with it."""
    return _offer(**{
        "ext_wins": True, "mime_indexable": True, "upload": True, "since": 2, "preview": False,
        "wins_over_text_plain": True, **kw,
    })


def _repo_text(key: str, mime: str | None = None, *, code_language: str | None = None,
               extensions: tuple[str, ...] | None = None, fmt: str = "txt", packs_source_lines: bool = False) -> FileType:
    """A repository source file read as text; only a repository's extension filter offers it.

    With *code_language*, a repository file is a CODE_FILE read as line spans (no grammar). Its parse
    format stays text: another connector's file of that extension is still text, and a repository
    file is sent to the parsing service under ``LINE_SPAN_SERVICE_EXTENSION``."""
    return FileType(
        key=key, format=fmt, extensions=extensions or (key,),
        mimes=(mime,) if mime else (), repo_code=True, upload=mime is not None, filter=FilterRole.OFFER_REPOSITORY,
        plain_text=True, code_language=code_language, packs_source_lines=packs_source_lines,
    )


def _plain(key: str, extensions: tuple[str, ...] | None = None) -> FileType:
    """Text a connector deciding by extension stores as text/plain; nothing else about its reading changes."""
    return FileType(key=key, extensions=extensions or (key,), plain_text=True)


def _exclude(key: str, mime: str | None = None, *, alias: str | None = None,
             file_mime_map: bool = False) -> FileType:
    """A type PipesHub cannot index, offered so a sync can leave it out."""
    return FileType(
        key=key, extensions=(key,), mimes=(mime,) if mime else (), alias_mime=alias,
        filter=FilterRole.EXCLUDE_ONLY, upload=bool(mime or alias), file_mime_map=file_mime_map,
    )


def _stored(key: str, mime: str | None = None, *, alias: str | None = None,
            extensions: tuple[str, ...] | None = None, plain_text: bool = False) -> FileType:
    """A type the Node upload table stores but nothing indexes."""
    return FileType(
        key=key, extensions=extensions or (key,), mimes=(mime,) if mime else (),
        alias_mime=alias, upload=True, plain_text=plain_text,
    )


def _internal(key: str, *mimes: str, **kw: object) -> FileType:
    return FileType(key=key, mimes=mimes, internal=True, **kw)  # type: ignore[arg-type]


# Offered types come first, in the order the extension filter lists them; the exclude-only types
# follow in their filter order.
FILE_TYPES: tuple[FileType, ...] = (
    _offer(key="pdf", format="pdf", extensions=("pdf",),
           mimes=("application/pdf", "application/x-pdf", "application/acrobat", "application/vnd.pdf",
                  "text/pdf", "text/x-pdf"),
           mime_indexable=True, tier="heavy", mime_tier="heavy", kind="pdf", mime_kind="pdf",
           route=Route.PDF, reconcile=True, docling_name_ext=".pdf", file_mime_map=True, upload=True),
    _offer(key="docx", format="docx", extensions=("docx",), mimes=(_DOCX, f"{_DOCX}+xml"),
           mime_indexable=True, tier="heavy", mime_tier="heavy", kind="docling_docx",
           mime_kind="docling_docx", route=Route.DOCX, reconcile=True, ooxml_container=True,
           docling_name_ext=".docx", file_mime_map=True, upload=True),
    _offer(key="doc", format="doc", extensions=("doc",),
           mimes=("application/msword", "application/x-msword", "application/doc", "application/x-doc",
                  "zz-application/zz-winassoc-doc"),
           mime_indexable=True, tier="heavy", mime_tier="heavy", kind="docling_docx",
           mime_kind="docling_docx", route=Route.DOC, reconcile=True, libreoffice_from="doc",
           docling_name_ext=".docx", legacy_parser=True, file_mime_map=True, upload=True),
    _offer(key="pptx", format="pptx", extensions=("pptx",), mimes=(_PPTX, f"{_PPTX}+xml"),
           mime_indexable=True, tier="heavy", mime_tier="heavy", kind="docling_docx",
           mime_kind="docling_docx", route=Route.PPTX, ooxml_container=True, docling_name_ext=".pptx",
           legacy_parser=True, file_mime_map=True, upload=True, chat_max_bytes=25 * _MIB),
    _offer(key="ppt", format="ppt", extensions=("ppt",),
           mimes=("application/vnd.ms-powerpoint", "application/x-mspowerpoint", "application/powerpoint",
                  "application/x-ppt", "zz-application/zz-winassoc-ppt"),
           mime_indexable=True, tier="heavy", mime_tier="heavy", kind="docling_docx",
           mime_kind="docling_docx", route=Route.PPT, libreoffice_from="ppt", docling_name_ext=".pptx",
           legacy_parser=True, file_mime_map=True, upload=True, chat_max_bytes=25 * _MIB),
    _offer(key="xlsx", format="xlsx", extensions=("xlsx",), mimes=(_XLSX, f"{_XLSX}+xml"),
           mime_indexable=True, tier="heavy", mime_tier="heavy", kind="excel_load",
           mime_kind="excel_load", route=Route.XLSX, reconcile=True, ooxml_container=True, legacy_parser=True,
           file_mime_map=True, upload=True),
    _offer(key="xls", format="xls", extensions=("xls",),
           mimes=("application/vnd.ms-excel", "application/x-msexcel", "application/x-excel",
                  "application/excel", "application/xls", "application/x-xls",
                  "zz-application/zz-winassoc-xls"),
           mime_indexable=True, tier="heavy", mime_tier="heavy", kind="excel_load",
           mime_kind="excel_load", route=Route.XLS, reconcile=True, libreoffice_from="xls", legacy_parser=True,
           file_mime_map=True, upload=True),
    _offer(key="csv", format="csv", extensions=("csv",),
           mimes=("text/csv", "application/csv", "text/comma-separated-values",
                  "text/x-comma-separated-values", "text/x-csv"),
           mime_indexable=True, tier="light", mime_tier="light", kind="csv", mime_kind="csv",
           route=Route.CSV, reconcile=True, legacy_parser=True, file_mime_map=True, upload=True),
    _offer(key="tsv", format="tsv", extensions=("tsv",),
           mimes=("text/tab-separated-values", "text/tsv", "application/tsv"),
           mime_indexable=True, tier="light", mime_tier="light", kind="csv", mime_kind="csv",
           route=Route.TSV, reconcile=True, legacy_parser=True, file_mime_map=True, upload=True),
    _offer(key="txt", format="txt", extensions=("txt",),
           mimes=("text/plain", "text/x-text", "text/txt", "application/text", "application/txt"),
           mime_indexable=True, tier="light", mime_tier="light", kind="text", mime_kind="text",
           route=Route.TXT, reconcile=True, file_mime_map=True, upload=True),
    _offer(key="md", format="md", extensions=("md", "markdown"),
           mimes=("text/markdown", "text/x-markdown", "text/x-md", "application/markdown",
                  "application/x-markdown"),
           mime_indexable=True, tier="light", mime_tier="light", kind="text", mime_kind="text",
           route=Route.MD, repo_code=True, reconcile=True, docling_name_ext=".md", legacy_parser=True,
           file_mime_map=True, upload=True),
    _offer(key="mdx", format="mdx", extensions=("mdx",),
           mimes=("text/mdx", "text/x-mdx", "application/mdx", "application/x-mdx"),
           mime_indexable=True, tier="light", mime_tier="light", kind="text", mime_kind="text",
           route=Route.MDX, reconcile=True, docling_name_ext=".md", legacy_parser=True,
           file_mime_map=True, upload=True),
    _offer(key="html", format="html", extensions=("html",),
           mimes=("text/html", "application/xhtml+xml", "application/xhtml", "text/xhtml",
                  "application/html"),
           mime_indexable=True, tier="light", mime_tier="light", kind="text", mime_kind="text",
           route=Route.HTML, repo_code=True, reconcile=True, legacy_parser=True, file_mime_map=True,
           upload=True),
    _offer(key="png", format="png", extensions=("png",),
           mimes=("image/png", "image/x-png", "application/png", "application/x-png",
                  "image/vnd.mozilla.apng"),
           mime_indexable=True, tier="heavy", mime_tier="heavy", route=Route.IMAGE, legacy_parser=True,
           file_mime_map=True, upload=True),
    _offer(key="jpeg", format="jpg", extensions=("jpg", "jpeg"),
           mimes=("image/jpeg", "image/jpg", "image/x-jpeg", "image/x-jpg", "image/pjpeg"),
           mime_indexable=True, tier="heavy", mime_tier="heavy", route=Route.IMAGE, legacy_parser=True,
           file_mime_map=True, upload=True),
    _offer(key="webp", format="webp", extensions=("webp",), mimes=("image/webp", "image/x-webp"),
           mime_indexable=True, tier="heavy", mime_tier="heavy", route=Route.IMAGE, legacy_parser=True,
           file_mime_map=True, upload=True),
    _offer(key="svg", format="svg", extensions=("svg",),
           mimes=("image/svg+xml", "image/svg", "application/svg+xml", "text/xml-svg",
                  "application/xml-svg"),
           mime_indexable=True, tier="heavy", mime_tier="heavy", route=Route.IMAGE, legacy_parser=True,
           file_mime_map=True, upload=True),
    # Read as PNG (``ImageParser.parse_image``): vision models refuse these media types. A TIFF gives one image per frame.
    _offer(key="gif", format="gif", extensions=("gif",), mimes=("image/gif",),
           mime_indexable=True, tier="heavy", mime_tier="heavy", route=Route.IMAGE, legacy_parser=True,
           file_mime_map=True, upload=True, since=8, route_since=8),
    _offer(key="bmp", format="bmp", extensions=("bmp",), mimes=("image/bmp",),
           mime_indexable=True, tier="heavy", mime_tier="heavy", route=Route.IMAGE, legacy_parser=True,
           file_mime_map=True, upload=True, since=8, route_since=8),
    _offer(key="tiff", format="tiff", extensions=("tiff", "tif"), mimes=("image/tiff",),
           mime_indexable=True, tier="heavy", mime_tier="heavy", route=Route.IMAGE, legacy_parser=True,
           file_mime_map=True, upload=True, since=8, route_since=8),
    FileType(key="heic", format="heic", extensions=("heic",), mimes=("image/heic",),
             filter=FilterRole.OFFER_LEGACY, preview=True, legacy_parser=True, file_mime_map=True,
             upload=True),
    FileType(key="heif", format="heif", extensions=("heif",), mimes=("image/heif",),
             filter=FilterRole.OFFER_LEGACY, preview=True, legacy_parser=True, file_mime_map=True,
             upload=True),
    _offer(key="epub", format="epub", extensions=("epub",), mimes=("application/epub+zip",),
           mime_indexable=True, route=Route.EPUB, file_mime_map=True, upload=True),
    _offer(key="sql_table", format="sql_table", extensions=("sql_table",),
           mimes=("application/vnd.sql.table", "application/sql_table"), mime_indexable=True,
           tier="light", kind="text", route=Route.SQL_TABLE, reconcile=True, legacy_parser=True,
           internal=True),
    _offer(key="sql_view", format="sql_view", extensions=("sql_view",),
           mimes=("application/vnd.sql.view", "application/sql_view"), mime_indexable=True,
           tier="light", kind="text", route=Route.SQL_VIEW, reconcile=True, legacy_parser=True,
           internal=True),
    # The tree-sitter parser's own key in the in-process parser set, not an extension.
    FileType(key="code", extensions=("code",), filter=FilterRole.OFFER_LEGACY, preview=True,
             legacy_parser=True, internal=True),
    # The extension a repository source with no grammar is sent to the parsing service under, so the
    # code parser reads it: an extension of its own would also decide other connectors' files.
    FileType(key=LINE_SPAN_SERVICE_EXTENSION, format="code", extensions=(LINE_SPAN_SERVICE_EXTENSION,),
             internal=True),
    _code("py", ("text/x-python", "text/x-python-script", "text/x-script.python")),
    _code("js", ("application/javascript", "text/javascript"), extensions=("js", "jsx", "mjs", "cjs")),
    _code("ts", ("application/typescript",), extensions=("ts", "tsx")),
    _code("java", ("text/x-java-source",)),
    _code("c", ("text/x-c", "text/x-csrc"), extensions=("c", "h")),
    _code("cpp", ("text/x-c++", "text/x-c++src"), extensions=("cpp", "cc", "cxx", "hpp", "hxx")),
    _code("cs", ("text/x-csharp",)),
    _code("go", ("text/x-go",)),
    _code("rs", ("text/x-rust",)),
    _code("rb", ("text/x-ruby",)),
    _code("php", ("text/x-php",)),
    _code("swift", ("text/x-swift",)),
    _code("kt", ("text/x-kotlin",), extensions=("kt", "kts")),
    _code("dart", ("application/dart",)),
    _code("sh", ("application/x-sh", "text/x-sh", "text/x-shellscript"), extensions=("sh", "bash"),
          fmt="txt"),
    _grammar("pyi", extensions=("pyi", "pyx", "pxd")),
    _grammar("mts", repo_code=False),
    _grammar("cts", repo_code=False),
    _grammar("scala", ("text/x-scala",)),
    _grammar("groovy", ("text/x-groovy",)),
    _grammar("gradle"),
    _grammar("lua", ("text/x-lua",)),
    _offer(key="htm", format="html", extensions=("htm",), alias_mime="text/html", tier="light",
           kind="text", route=Route.HTML, route_since=2, repo_code=True, file_mime_map=True, upload=True),
    FileType(key="blocks", format="blocks", extensions=("blocks",), mimes=("application/blocks",),
             mime_indexable=True, mime_tier="light", route=Route.BLOCKS,
             filter=FilterRole.OFFER_LEGACY, preview=True, internal=True),
    _offer(key="json", format="json", extensions=("json",), mimes=("application/json",),
           mime_indexable=True, tier="light", mime_tier="light", kind="text", mime_kind="text",
           route=Route.JSON, legacy_parser=True, file_mime_map=True, upload=True, packs_source_lines=True),
    _offer(key="yaml", format="yaml", extensions=("yaml", "yml"),
           mimes=("application/yaml", "application/x-yaml", "text/yaml"), mime_indexable=True,
           tier="light", mime_tier="light", kind="text", mime_kind="text", route=Route.YAML,
           legacy_parser=True, file_mime_map=True, upload=True, upload_mime="application/x-yaml", packs_source_lines=True),
    _new(key="msg", format="msg", extensions=("msg",), mimes=("application/vnd.ms-outlook",),
         tier="light", mime_tier="light", kind="text", mime_kind="text", route=Route.MSG,
         blocks_like="html"),
    # A row stored as text/plain keeps the text path it had (wins_over_text_plain=False): a mail's source is text.
    _new(key="eml", format="eml", extensions=("eml",), mimes=("message/rfc822",), wins_over_text_plain=False,
         tier="light", mime_tier="light", kind="text", mime_kind="text", route=Route.EML,
         blocks_like="html", since=9, route_since=9),
    _new(key="odt", format="odt", extensions=("odt",), mimes=("application/vnd.oasis.opendocument.text",),
         tier="heavy", mime_tier="heavy", kind="docling_docx", mime_kind="docling_docx",
         route=Route.LIBREOFFICE_DOCX, odf_container=True, libreoffice_from="odt", blocks_like="docx"),
    _new(key="rtf", format="rtf", extensions=("rtf",),
         mimes=("application/rtf", "text/rtf", "application/x-rtf"), tier="heavy", mime_tier="heavy",
         kind="docling_docx", mime_kind="docling_docx", route=Route.LIBREOFFICE_DOCX,
         libreoffice_from="rtf", blocks_like="docx", upload_mime="text/rtf"),
    _new(key="xlsm", format="xlsx", extensions=("xlsm",), mimes=(_XLSM,), tier="heavy",
         mime_tier="heavy", kind="excel_load", mime_kind="excel_load", route=Route.XLSX,
         ooxml_container=True, blocks_like="xlsx"),
    # Stored as text/x-log, which nothing read before, so a new file takes the capped text route; a row
    # stored as text/plain keeps the text path it had (wins_over_text_plain=False).
    _new(key="log", format="log", extensions=("log",), mimes=("text/x-log",), wins_over_text_plain=False,
         tier="light", mime_tier="light", kind="text", mime_kind="text", route=Route.PLAIN_TEXT,
         prep=Prep.CAPPED_TEXT, blocks_like="txt"),
    # Stored as text/x-cfg, which nothing read before, so a new file takes the capped text route; a row
    # stored as text/plain keeps the text path it had (wins_over_text_plain=False).
    _new(key="cfg", format="cfg", extensions=("cfg",), mimes=("text/x-cfg",), wins_over_text_plain=False,
         tier="light", mime_tier="light", kind="text", mime_kind="text", route=Route.PLAIN_TEXT,
         prep=Prep.CAPPED_TEXT, blocks_like="txt"),
    _new(key="docm", format="docm", extensions=("docm",), mimes=(_DOCM,), tier="heavy",
         mime_tier="heavy", kind="docling_docx", mime_kind="docling_docx", route=Route.DOCX,
         prep=Prep.OOXML_WORD, ooxml_container=True, blocks_like="docx"),
    _new(key="dotx", format="dotx", password_check_by_name=False, extensions=("dotx",), mimes=(f"{_DOCX_BASE}.template",),
         tier="heavy", mime_tier="heavy", kind="docling_docx", mime_kind="docling_docx",
         route=Route.DOCX, prep=Prep.OOXML_WORD, ooxml_container=True, blocks_like="docx"),
    _new(key="potx", format="potx", password_check_by_name=False, extensions=("potx",), mimes=(f"{_PPTX_BASE}.template",),
         tier="heavy", mime_tier="heavy", kind="docling_docx", mime_kind="docling_docx",
         route=Route.PPTX, prep=Prep.OOXML_SLIDES, ooxml_container=True, blocks_like="pptx"),
    # Read as the pptx it is: python-pptx opens a macro-enabled deck, so nothing rewrites it first.
    _new(key="pptm", format="pptx", extensions=("pptm",),
         mimes=("application/vnd.ms-powerpoint.presentation.macroEnabled.12",), tier="heavy",
         mime_tier="heavy", kind="docling_docx", mime_kind="docling_docx", route=Route.PPTX,
         ooxml_container=True, blocks_like="pptx", since=3, route_since=4),
    # Exclude-only, in filter order.
    _exclude("zip", "application/zip", file_mime_map=True),
    _exclude("7z", "application/x-7z-compressed"),
    _exclude("rar", "application/x-rar-compressed"),
    _exclude("tar", "application/x-tar"),
    _exclude("gz", "application/gzip"),
    _exclude("tgz"),
    _exclude("bz2", "application/x-bzip2"),
    _exclude("xz", "application/x-xz"),
    _exclude("db", alias=_OCTET),
    _exclude("sqlite", "application/vnd.sqlite3"),
    _exclude("sqlite3"),
    _exclude("mdb", "application/x-msaccess"),
    _exclude("accdb"),
    _exclude("exe", "application/vnd.microsoft.portable-executable"),
    _exclude("dll", "application/x-msdownload"),
    _exclude("msi"),
    _exclude("bin", _OCTET),
    _exclude("iso"),
    _exclude("dmg"),
    _exclude("apk"),
    _exclude("jar"),
    _exclude("tmp"),
    _exclude("bak"),
    _exclude("swp"),
    _exclude("lock"),
    _exclude("mp4", "video/mp4"),
    _exclude("mov", "video/quicktime"),
    _exclude("avi", "video/x-msvideo"),
    _exclude("mkv", "video/x-matroska"),
    _exclude("webm", "video/webm"),
    _exclude("wmv", "video/x-ms-wmv"),
    _exclude("mp3", "audio/mpeg"),
    _exclude("wav", "audio/wav"),
    _exclude("flac", "audio/flac"),
    _exclude("m4a", "audio/x-m4a"),
    _exclude("aac", "audio/aac"),
    _exclude("ogg", "application/ogg"),
    # Repository sources read as text; offered by the repository extension filter only.
    *(_repo_text(k) for k in ("vue", "svelte", "pl", "pm", "r", "ex", "exs", "erl", "hs", "clj", "cljs",
                              "zsh", "fish", "ps1", "scss", "sass", "less")),
    _repo_text("proto", code_language="protobuf"),
    *(_repo_text(k) for k in ("graphql", "gql", "tf", "tfvars")),
    _repo_text("css", "text/css", packs_source_lines=True),
    _repo_text("sql", "application/sql"),
    # Source with no tree-sitter grammar: a CODE_FILE read as line spans.
    _repo_text("objc", code_language="objective-c", extensions=("m",)),
    _repo_text("objcpp", code_language="objective-cpp", extensions=("mm",)),
    _repo_text("gn", code_language="gn", extensions=("gn", "gni")),
    _repo_text("mojom", code_language="mojom", extensions=("mojom", "test-mojom")),
    _repo_text("idl", code_language="idl", extensions=("idl", "webidl")),
    _repo_text("pdl", code_language="pdl"),
    _repo_text("grdp", code_language="grdp"),
    # Text the OS mime table guesses a type for that no reader takes.
    *(_plain(k) for k in ("toml", "grd", "bat", "rst", "info", "nc", "webmanifest", "fbs", "dot", "tpl")),
    # Stored as uploads too: a coding engine writes its fix as a .patch/.diff under out/, and a refused upload lost it.
    *(_stored(k, alias="text/plain", plain_text=True) for k in ("patch", "diff")),
    # PipesHub's own types: connectors write these mimes, no file carries them.
    _internal("gmail", "text/gmail_content", "application/vnd.google-apps.gmail", format="html",
              mime_indexable=True, mime_tier="light", route=Route.GMAIL),
    _internal("google_slides", "application/vnd.google-apps.presentation", format="pptx",
              mime_indexable=True, route=Route.GOOGLE_SLIDES),
    _internal("google_docs", "application/vnd.google-apps.document", format="docx",
              mime_indexable=True, route=Route.GOOGLE_DOCS),
    _internal("google_sheets", "application/vnd.google-apps.spreadsheet", format="xlsx",
              mime_indexable=True, route=Route.GOOGLE_SHEETS),
    _internal("google_drive_folder", "application/vnd.google-apps.folder"),
    _internal("folder", "text/directory", "application/vnd.folder"),
    _internal("notion_text", "notion/text"),
    _internal("notion_page_comment_text", "notion/pageCommentText"),
    _internal("sql_column", "application/vnd.sql.column"),
    _internal("genesis_32x_rom", "application/x-genesis-32x-rom"),
    _internal("unknown", "application/unknown"),
    # Stored by the upload table; nothing indexes them.
    _stored("gdoc", alias="application/vnd.google-apps.document"),
    _stored("gsheet", alias="application/vnd.google-apps.spreadsheet"),
    _stored("gslides", alias="application/vnd.google-apps.presentation"),
    _stored("gdraw", "application/vnd.google-apps.drawing"),
    _stored("gform", "application/vnd.google-apps.form"),
    _stored("gmap", "application/vnd.google-apps.map"),
    _stored("gsite", "application/vnd.google-apps.site"),
    _stored("gscript", "application/vnd.google-apps.script"),
    _stored("jp2", "image/jp2"),
    _stored("jpx", "image/jpx"),
    _stored("jpm", "image/jpm"),
    _stored("jxl", "image/jxl"),
    _stored("jxs", "image/jxs"),
    _stored("ico", "image/x-icon"),
    _stored("psd", "image/vnd.adobe.photoshop"),
    _stored("avif", "image/avif"),
    _stored("jxr", "image/jxr"),
    _stored("icns", "image/x-icns"),
    _stored("ods", "application/vnd.oasis.opendocument.spreadsheet"),
    _stored("odp", "application/vnd.oasis.opendocument.presentation"),
    FileType(key="xml", extensions=("xml",), mimes=("application/xml",), file_mime_map=True, upload=True,
             upload_mime="text/xml", plain_text=True),
    FileType(key="p7m", extensions=("p7m",), mimes=("application/pkcs7-mime", "application/x-pkcs7-mime"),
             upload=True, envelope=True),
    _stored("appmdx", alias="application/mdx"),
    _stored("zst", "application/zstd"),
    _stored("cab", "application/vnd.ms-cab-compressed"),
    _stored("rpm", "application/x-rpm"),
    _stored("deb", "application/vnd.debian.binary-package"),
    _stored("cpio", "application/x-cpio"),
    _stored("lz", "application/lzip"),
    _stored("ape", "audio/ape"),
    _stored("amr", "audio/amr"),
    _stored("au", "audio/basic"),
    _stored("qcp", "audio/qcelp"),
    _stored("midi", "audio/midi", extensions=("midi", "mid")),
    _stored("flv", "video/x-flv"),
    _stored("3gp", "video/3gpp"),
    _stored("ttf", "font/ttf"),
    _stored("otf", "font/otf"),
    _stored("woff", "font/woff"),
    _stored("woff2", "font/woff2"),
    _stored("eot", "application/vnd.ms-fontobject"),
    _stored("xlt", alias="application/vnd.ms-excel"),
    _stored("xlm", alias="application/vnd.ms-excel"),
    _stored("pps", alias="application/vnd.ms-powerpoint"),
    _stored("pot", alias="application/vnd.ms-powerpoint"),
    _stored("ott", "application/vnd.oasis.opendocument.text-template"),
    _stored("ots", "application/vnd.oasis.opendocument.spreadsheet-template"),
    _stored("otp", "application/vnd.oasis.opendocument.presentation-template"),
    _stored("odg", "application/vnd.oasis.opendocument.graphics"),
    _stored("odf", "application/vnd.oasis.opendocument.formula"),
    _stored("dat", alias=_OCTET),
    _stored("so", "application/x-sharedlib"),
    _stored("dylib", "application/x-mach-o-dylib"),
    _stored("wopitest", alias=_DOCX),
    _stored("wopitestx", alias=_DOCX),
    _stored("dwg", "image/vnd.dwg"),
    _stored("dxf", "image/vnd.dxf"),
    _stored("x3d", "model/x3d+xml"),
    _stored("glb", "model/gltf-binary"),
    _stored("gltf", "model/gltf+json"),
    _stored("stl", "model/stl"),
    _stored("3mf", "application/vnd.ms-package.3dmanufacturing-3dmodel+xml"),
    _stored("kml", "application/vnd.google-earth.kml+xml"),
    _stored("kmz", "application/vnd.google-earth.kmz"),
    _stored("gpx", "application/gpx+xml"),
    _stored("shp", "application/vnd.shp"),
    _stored("shx", "application/vnd.shx"),
    _stored("dbf", "application/x-dbf"),
    _stored("geojson", "application/geo+json"),
    _stored("fits", "application/fits"),
    _stored("dcm", "application/dicom"),
    _stored("nii", "application/x-nifti"),
    _stored("mrc", "application/marc"),
    _stored("pages", "application/x-iwork-pages-sffpages"),
    _stored("numbers", "application/x-iwork-numbers-sffnumbers"),
    _stored("key", "application/x-iwork-keynote-sffkey"),
)


# --------------------------------------------------------------------------- lookups


def normalize_extension(extension: str | None) -> str:
    return (extension or "").lower().lstrip(".")


def normalize_mime(mime_type: str | None) -> str:
    return (mime_type or "").split(";")[0].strip().lower()


def _index_extensions() -> dict[str, FileType]:
    index: dict[str, FileType] = {}
    for ft in FILE_TYPES:
        for ext in ft.extensions:
            if ext in index:
                raise ValueError(f"extension {ext!r} belongs to {index[ext].key} and {ft.key}")
            index[ext] = ft
    return index


def _index_mimes() -> dict[str, FileType]:
    index: dict[str, FileType] = {}
    for ft in FILE_TYPES:
        for mime in ft.mimes:
            key = normalize_mime(mime)
            if key in index:
                raise ValueError(f"mime {mime!r} belongs to {index[key].key} and {ft.key}")
            index[key] = ft
    return index


_BY_EXTENSION: Final = _index_extensions()
_BY_MIME: Final = _index_mimes()

# The types only this build reads (``edition.extra_file_types``), outside the table: they are asked for where nothing in it
# reads the file, so no file that had a reader changes it, and never for a repository's code file.
def _build_types(readers: dict[str, Callable[[bytes], str]]) -> dict[str, FileType]:
    if read := sorted(ext for ext in readers if (known := _BY_EXTENSION.get(ext)) is not None and known.ext_indexable):
        raise ValueError(f"the table already reads: {', '.join(read)}")
    return {
        ext: FileType(
            key=ext, format="md", extensions=(ext,), ext_indexable=True, tier="light", kind="text", route=Route.MD,
            blocks_like="md", to_markdown=to_markdown,
        )
        for ext, to_markdown in readers.items()
    }


EXTRA_TYPES: Final = _build_types(extra_file_types())


def extra_type(extension: object) -> FileType | None:
    """The build's own type for *extension*, or None."""
    return EXTRA_TYPES.get(normalize_extension(extension)) if isinstance(extension, str) else None


def by_extension(extension: str | None) -> FileType | None:
    return _BY_EXTENSION.get(normalize_extension(extension))


def by_mime(mime_type: str | None) -> FileType | None:
    return _BY_MIME.get(normalize_mime(mime_type))


def mime_for_extension(extension: str | None) -> str | None:
    """The mime a connector that files by extension stores for it, or None when the registry has no say.

    Only text and source the registry maps to one reader are text/plain, whatever an OS mime table
    guesses for them. Every other extension keeps the connector's own rule: a type that owns a mime
    may share its extension with a file of another reader (.pot, .dat, .gdoc), and a changed mime
    spelling would send the record to the indexer again.
    """
    ft = by_extension(extension)
    if ft is not None and not ft.internal and (ft.plain_text or ft.code_language):
        return TEXT_PLAIN_MIME
    return None


def mime_roles(mime: str) -> frozenset[MimeRole]:
    return _MIME_ROLES.get(mime, frozenset())


def _spellings(role: MimeRole) -> Iterator[tuple[str, FileType]]:
    for ft in FILE_TYPES:
        for mime in ft.mimes:
            if role in mime_roles(mime):
                yield mime, ft


def _extensions(types: Iterable[FileType]) -> Iterator[str]:
    for ft in types:
        yield from ft.extensions


def _mime_side(table: dict[str, FileType]) -> dict[str, FileType]:
    """Lower-cased spellings for the consumers that lower-case the mime before matching."""
    return {m.lower(): ft for m, ft in table.items()}


_EXTENSION_RE: Final = re.compile(r"[a-z0-9][a-z0-9_+-]{0,15}")
_ROLE_NEEDS: Final[dict[MimeRole, str]] = {
    "gate": "mime_indexable", "tier": "mime_tier", "kind": "mime_kind", "parse": "format",
}


def _problems() -> Iterator[str]:
    owned = {m: ft for ft in FILE_TYPES for m in ft.mimes}
    for ft in FILE_TYPES:
        if ft.key != ft.key.lower():
            yield f"{ft.key}: key is not lower case"
        for ext in ft.extensions:
            if not _EXTENSION_RE.fullmatch(ext):
                yield f"{ft.key}: extension {ext!r} is not a lower-case extension"
        if ft.filter is FilterRole.OFFER and not ft.ext_indexable:
            yield f"{ft.key}: offered, but the gate refuses its extension"
        if ft.filter is FilterRole.OFFER_LEGACY and ft.ext_indexable:
            yield f"{ft.key}: OFFER_LEGACY, but the gate accepts its extension"
        if ft.filter is FilterRole.EXCLUDE_ONLY and ft.indexable:
            yield f"{ft.key}: exclude-only, but indexable"
        if ft.filter is FilterRole.OFFER_REPOSITORY and (ft.ext_indexable or not ft.repo_code):
            yield f"{ft.key}: offered to repositories, but not a repository-only type"
        if ft.alias_mime is not None and (ft.mimes or owned.get(ft.alias_mime) in (None, ft)):
            yield f"{ft.key}: alias_mime must be another type's mime, on a type owning none"
        if ft.mime_indexable and not any("gate" in mime_roles(m) for m in ft.mimes):
            yield f"{ft.key}: mime_indexable with no mime the gate matches"
    for mime, roles in _MIME_ROLES.items():
        ft = owned.get(mime)
        if ft is None:
            yield f"roles for {mime!r}, which no type owns"
            continue
        for role, field in _ROLE_NEEDS.items():
            if role in roles and not getattr(ft, field):
                yield f"{mime!r} has role {role} but {ft.key}.{field} is unset"
    for mime in _EXT_HINT_OVERRIDES:
        if normalize_mime(mime) not in _BY_MIME:
            yield f"extension hint for {mime!r}, which no type owns"


def _validate() -> None:
    problems = list(_problems())
    if problems:
        raise ValueError("file type registry: " + "; ".join(problems))


_validate()


# --------------------------------------------------------------------------- derived lists

# Tuples, not sets: the gate matches whatever a producer sent, and a list or dict mime must read
# as "not supported" rather than raise on hashing.
GATE_MIMES: Final = tuple(sorted(m for m, ft in _spellings("gate") if ft.mime_indexable))
GATE_EXTENSIONS: Final = tuple(sorted(_extensions(ft for ft in FILE_TYPES if ft.ext_indexable)))

REPO_CODE_EXTENSIONS: Final = frozenset(_extensions(ft for ft in FILE_TYPES if ft.repo_code))
GRAMMAR_EXTENSIONS: Final = frozenset(_extensions(ft for ft in FILE_TYPES if ft.grammar))
CODE_LANGUAGE_BY_EXTENSION: Final = {
    ext: ft.code_language for ft in FILE_TYPES if ft.code_language for ext in ft.extensions
}
CODE_MIMES: Final = frozenset(m for m, _ in _spellings("code"))

EXCLUDE_ONLY_EXTENSIONS: Final = tuple(
    _extensions(ft for ft in FILE_TYPES if ft.filter is FilterRole.EXCLUDE_ONLY)
)

RECONCILED_MIMES: Final = frozenset(m for m, _ in _spellings("reconcile"))
RECONCILED_EXTENSIONS: Final = frozenset(_extensions(ft for ft in FILE_TYPES if ft.reconcile))

MIME_FORMATS: Final = {m: ft.format for m, ft in _spellings("parse") if ft.format}
EXTENSION_FORMATS: Final = {
    ext: ft.format for ft in FILE_TYPES if ft.format for ext in ft.extensions
}

MIME_EXTENSION_HINTS: Final = {
    **{m: ft.extensions[0] for m, ft in _spellings("ext_hint") if ft.extensions},
    **_EXT_HINT_OVERRIDES,
}

OOXML_EXTENSIONS: Final = frozenset(_extensions(
    ft for ft in FILE_TYPES if ft.ooxml_container and ft.password_check_by_name
))
OOXML_MIMES: Final = frozenset(m.lower() for m, ft in _spellings("ooxml") if ft.password_check_by_name)

DOCLING_NAME_EXTENSIONS: Final = {
    ext: ft.docling_name_ext for ft in FILE_TYPES if ft.docling_name_ext for ext in ft.extensions
}
DOCLING_FORMATS: Final = tuple(
    dict.fromkeys(ft.format for ft in FILE_TYPES if ft.docling_name_ext and ft.format)
)

FILE_MIME_MAP: Final = {
    ext: ft.canonical_mime for ft in FILE_TYPES if ft.file_mime_map for ext in ft.extensions
}

# Every spelling of a type the gate takes by mime, case and parameters aside. Source code is left
# out: the code route is chosen by the exact code mimes (or the extension), so a code mime in
# another spelling stays as unknown as it always was.
_ROUTED_MIMES: Final = {
    normalize_mime(m): ft
    for ft in FILE_TYPES
    if ft.mime_indexable and ft.route is not Route.CODE
    for m in ft.mimes
}


def _routed_spellings(field: str) -> dict[str, FileType]:
    return {m: ft for m, ft in _ROUTED_MIMES.items() if getattr(ft, field)}


_TIER_BY_MIME: Final = {
    **_mime_side({m: ft for m, ft in _spellings("tier") if ft.mime_tier}),
    **_routed_spellings("mime_tier"),
}
_KIND_BY_MIME: Final = {
    **_mime_side({m: ft for m, ft in _spellings("kind") if ft.mime_kind}),
    **_routed_spellings("mime_kind"),
}
_FORMAT_BY_MIME: Final = {
    **{normalize_mime(m): ft.format for m, ft in _spellings("parse") if ft.format},
    **{m: ft.format for m, ft in _routed_spellings("format").items()},
}
_TIER_BY_FORMAT: Final = {ft.format: ft.tier or ft.mime_tier for ft in FILE_TYPES if ft.format and (ft.tier or ft.mime_tier)}


def _kind_by_format() -> dict[str, str]:
    """The kind of each parse format: its own type's (`txt` is text, though code read as text shares it), else the one
    kind every type of that format has. A format with no kind (an image, epub, blocks) is left out."""
    kinds: dict[str, set[str]] = {}
    for ft in FILE_TYPES:
        if ft.format and (ft.kind or ft.mime_kind):
            kinds.setdefault(ft.format, set()).add(ft.kind or ft.mime_kind)  # type: ignore[arg-type]
    index: dict[str, str] = {}
    for fmt, found in kinds.items():
        own = _BY_EXTENSION.get(fmt)
        own_kind = own.kind or own.mime_kind if own is not None else None
        if own_kind or len(found) == 1:
            index[fmt] = own_kind or next(iter(found))
    return index


_KIND_BY_FORMAT: Final = _kind_by_format()


# The mimes the dispatch matched before the registry's second version, each as it matched it
# (exactly), and the extensions it had a branch for. Whatever these route keeps that route.
_MAIN_CHAIN_MIMES: Final = {
    **{
        ft.mimes[0]: ft
        for ft in FILE_TYPES
        if ft.since == 1 and ft.mime_indexable and ft.route not in (None, Route.CODE) and ft.mimes
    },
    "image/jpg": _BY_MIME["image/jpg"],
}
_MAIN_CHAIN_EXTENSIONS: Final = {
    ext: ft
    for ft in FILE_TYPES
    if ft.since == 1 and ft.route_since == 1 and ft.ext_indexable and ft.route not in (None, Route.CODE)
    for ext in ft.extensions
}


# The table mimes a source can put on a log or config file (Jira keeps the uploader's label).
_TABULAR_TEXT_MIMES: Final = frozenset(m for ft in FILE_TYPES if ft.route in (Route.CSV, Route.TSV) for m in ft.mimes)


def _new_type_wins(ft: FileType, mime_type: object, *, is_code_file_record: bool = False) -> bool:
    """Whether a type the extension decides is read as itself rather than as its stored mime.

    Only where the dispatch read nothing before: a mime it had a branch for keeps that branch
    (a .log stored as application/json stays JSON), except text/plain for the packages whose raw
    bytes were read as text, and a table mime on a .log or .cfg: read as a table, every blank line
    of a log opened a new table with its own model calls. A CODE_FILE was judged on its extension
    and refused, so it is free.
    """
    if is_code_file_record or not isinstance(mime_type, str):
        return True
    if mime_type in CODE_MIMES:
        return False
    if mime_type == "text/plain":
        return ft.wins_over_text_plain
    if ft.route is Route.PLAIN_TEXT and mime_type in _TABULAR_TEXT_MIMES:
        return True
    return mime_type not in _MAIN_CHAIN_MIMES


# xlsm had its parse kind by extension before it was indexable; it keeps it whatever the mime.
_KIND_BY_EXTENSION_BEFORE: Final = frozenset({"xlsm"})


def reads_as_source(mime_type: object, extension: object) -> bool:
    """Whether the dispatch reads a file as source code from its mime or extension (the record
    type adds more: a repository's text/plain files)."""
    return (isinstance(mime_type, str) and mime_type in CODE_MIMES) or (
        isinstance(extension, str) and normalize_extension(extension) in GRAMMAR_EXTENSIONS
    )


def _extension_decides(ft: FileType, mime_type: object) -> bool:
    return not ft.ext_wins or _new_type_wins(ft, mime_type)


def _labels_reader(extension: str | None, mime_type: str | None) -> Dispatch | None:
    """The reader the labels select; none for a malformed mime (not a string), which the old rule judges as before."""
    return labels_route(extension, mime_type) if isinstance(mime_type, str) or not mime_type else None


def tier(extension: str | None, mime_type: str | None) -> Tier:
    """Parse tier: the tier of the reader the labels select (`labels_route`); for labels that select none, by
    extension, else by mime, else heavy (the safe side for an unknown format).

    Both labels are normalised before anything is looked up, so a malformed one fails the same way whatever the other.
    """
    mime_key = (mime_type or "").lower()
    ext_key = normalize_extension(extension)
    reader = read_tier(_labels_reader(extension, mime_type))
    if reader is not None:
        return reader
    ft = _BY_EXTENSION.get(ext_key)
    if ft is not None and ft.tier and _extension_decides(ft, mime_type):
        return ft.tier
    ft = _TIER_BY_MIME.get(mime_key) or _TIER_BY_MIME.get(normalize_mime(mime_key))
    if ft is not None and ft.mime_tier:
        return ft.mime_tier
    return "heavy"


def kind(extension: str | None, mime_type: str | None) -> str | None:
    """Parse kind: the kind of the reader the labels select (`labels_route`); for labels that select none, or a reader
    with no kind, by extension, else by mime, else None. A malformed extension fails before anything is looked up."""
    ext_key = normalize_extension(extension)
    reader = read_kind(_labels_reader(extension, mime_type))
    if reader is not None:
        return reader
    ft = _BY_EXTENSION.get(ext_key)
    if ft is not None and ft.kind and (_extension_decides(ft, mime_type) or ft.key in _KIND_BY_EXTENSION_BEFORE):
        return ft.kind
    mime_key = (mime_type or "").lower()
    ft = _KIND_BY_MIME.get(mime_key) or _KIND_BY_MIME.get(normalize_mime(mime_key))
    return ft.mime_kind if ft is not None else None


def extension_for_mime(mime_type: str | None) -> str | None:
    """The extension a mime type stands for, by its hint, in any case and with any parameters."""
    hint = MIME_EXTENSION_HINTS.get(mime_type)  # type: ignore[arg-type]
    if hint is not None or not isinstance(mime_type, str):
        return hint
    return _HINTS_BY_NORMALIZED_MIME.get(normalize_mime(mime_type))


def _hints_by_normalized_mime() -> dict[str, str]:
    """The hints keyed by normalised mime; one naming another type's extension (pptm -> ppt) stays
    exact-only, so a new spelling of it names nothing it did not name before."""
    index: dict[str, str] = {}
    for mime, ext in MIME_EXTENSION_HINTS.items():
        owner = _BY_MIME.get(normalize_mime(mime))
        if ";" in mime or owner is None or (owner.extensions and ext not in owner.extensions):
            continue
        index.setdefault(normalize_mime(mime), ext)
    return index


_HINTS_BY_NORMALIZED_MIME: Final = _hints_by_normalized_mime()


def _ext_type(extension: object) -> FileType | None:
    return _BY_EXTENSION.get(normalize_extension(extension)) if isinstance(extension, str) else None


def _mime_type(mime_type: object) -> FileType | None:
    return _ROUTED_MIMES.get(normalize_mime(mime_type)) if isinstance(mime_type, str) else None


def ext_wins(extension: str | None) -> bool:
    """Whether the extension alone decides how the file is read."""
    ft = _ext_type(extension)
    return ft is not None and ft.ext_wins


def service_extension(mime_type: str | None, extension: str | None, record_name: str | None) -> str | None:
    """The extension a request to the parsing service carries: the file's own, else the mime's, else the name's suffix."""
    if extension:
        return extension
    derived = extension_for_mime(mime_type)
    if not derived and record_name and "." in record_name:
        derived = record_name.rsplit(".", 1)[-1]
    return derived


def parse_format(mime_type: str | None, extension: str | None) -> str | None:
    """The parsing service's format key.

    A source file goes by its extension (a file read out of a git tree arrives as text/plain);
    otherwise the mime wins over the extension, as it always has. A type the extension decides
    goes by its extension wherever the mime named nothing that was read before.
    """
    ft = _BY_EXTENSION.get((extension or "").lower().lstrip("."))
    ext_format = ft.format if ft is not None else None
    if ft is not None and ext_format == "code":
        return ext_format
    if ft is not None and ft.ext_wins and _new_type_wins(ft, mime_type):
        return ext_format
    if mime_type and mime_type in MIME_FORMATS and _BY_MIME[normalize_mime(mime_type)].since == 1:
        return MIME_FORMATS[mime_type]
    if ft is not None and ft.since == 1 and ext_format:
        return ext_format
    if isinstance(mime_type, str) and (fmt := _FORMAT_BY_MIME.get(normalize_mime(mime_type))):
        return None if fmt == "eml" and normalize_extension(extension) in _NOT_MAIL_EXTENSIONS else fmt
    return ext_format


def blocks_like(extension: str | None) -> str | None:
    """The extension whose citations a type's blocks get: an .xlsm is cited like an .xlsx."""
    ft = _ext_type(extension)
    return ft.blocks_like if ft is not None and ft.blocks_like else extension


# The legacy dispatch's order after its mime-only branches: the first route the extension or the
# mime names wins.
_LEGACY_ORDER: Final = (
    Route.PDF, Route.EPUB, Route.DOCX, Route.DOC, Route.XLSX, Route.XLS, Route.CSV, Route.TSV,
    Route.HTML, Route.PPTX, Route.PPT, Route.MD, Route.MDX, Route.TXT, Route.SQL_TABLE,
    Route.SQL_VIEW, Route.JSON, Route.YAML, Route.IMAGE, Route.MSG, Route.EML, Route.LIBREOFFICE_DOCX,
    Route.PLAIN_TEXT,
)
_GOOGLE_ROUTES: Final = frozenset({Route.GOOGLE_SLIDES, Route.GOOGLE_DOCS, Route.GOOGLE_SHEETS})


def read_extension(mime_type: str | None, extension: str | None) -> str | None:
    """The extension a file is read by: a source's own document type (Google Docs, Sheets, Slides) is read as the
    format it is exported in, whatever extension it stores. Drive stores none for them (it gives ``fileExtension``
    only for binary content), and with none the name's suffix would stand in for it (``code_extension``), so a Doc
    named ``main.py`` would be read as source. Records stored before that keep the export's extension, which reads
    the same."""
    ft = _MAIN_CHAIN_MIMES.get(mime_type) if isinstance(mime_type, str) else None
    if ft is not None and ft.route in _GOOGLE_ROUTES and ft.format:
        return ft.format
    return extension


@dataclass(frozen=True, slots=True)
class Dispatch:
    route: Route
    file_type: FileType | None  # None for the code route, which the record decides


def _main_route(mime_type: object, extension: object, *, reads_as_code_file: bool) -> Dispatch | None:
    """The dispatch as it was before the registry's second version: exact spellings only."""
    mime = mime_type if isinstance(mime_type, str) else None
    by_mime = _MAIN_CHAIN_MIMES.get(mime) if mime is not None else None
    if by_mime is not None and by_mime.route in _GOOGLE_ROUTES:
        return Dispatch(by_mime.route, by_mime)  # type: ignore[arg-type]
    if mime == "text/html":
        return Dispatch(Route.HTML, by_mime)
    if reads_as_code_file:
        return Dispatch(Route.CODE, None)
    if mime == "text/plain":
        return Dispatch(Route.TXT, by_mime)
    if by_mime is not None and by_mime.route in (Route.BLOCKS, Route.GMAIL):
        return Dispatch(by_mime.route, by_mime)  # type: ignore[arg-type]
    by_ext = _MAIN_CHAIN_EXTENSIONS.get(extension) if isinstance(extension, str) else None
    return _first_in_order(by_ext, by_mime)


def _first_in_order(by_ext: FileType | None, by_mime: FileType | None) -> Dispatch | None:
    for route in _LEGACY_ORDER:
        for ft in (by_ext, by_mime):
            if ft is not None and ft.route is route:
                return Dispatch(route, ft)
    return None


def _widened_route(mime_type: object, extension: object) -> Dispatch | None:
    """A route for what the dispatch read nothing of before: any case, parameters, alias spelling."""
    mime = normalize_mime(mime_type) if isinstance(mime_type, str) else None
    by_mime = _ROUTED_MIMES.get(mime) if mime else None
    if by_mime is not None and by_mime.route in _GOOGLE_ROUTES:
        return Dispatch(by_mime.route, by_mime)  # type: ignore[arg-type]
    if mime == "text/html":
        return Dispatch(Route.HTML, by_mime)
    if mime == "text/plain":
        return Dispatch(Route.TXT, by_mime)
    if by_mime is not None and by_mime.route in (Route.BLOCKS, Route.GMAIL):
        return Dispatch(by_mime.route, by_mime)  # type: ignore[arg-type]
    by_ext = _ext_type(extension)
    if by_ext is not None and not by_ext.ext_indexable:
        by_ext = None
    if by_ext is not None and by_mime is not None:
        # An existing type's spelling keeps its reader against a newer one's.
        if by_ext.since > 1 and by_mime.since == 1:
            by_ext = None
        elif by_mime.since > 1 and by_ext.since == 1:
            by_mime = None
    late = by_ext if by_ext is not None and by_ext.route_since > 1 else None
    found = _first_in_order(None if late else by_ext, by_mime)
    if found is None and late is not None and late.route is not None:
        # htm reaches its HTML branch only when the mime names nothing.
        return Dispatch(late.route, late)
    return found


def code_extension(extension: object, file_path: object, record_name: object) -> object:
    """The extension the dispatch reads a record by: its own, else its path's or its name's (lower case).

    A CODE_FILE's mime is not trustworthy (repository walkers default it to text/plain) and a
    connector does not always fill `extension`, so the path and the name stand in for it. The
    record's own value stays intact for reconciliation, tier and generic dispatch.
    """
    if extension and extension != "unknown":
        return extension
    for label in (file_path, record_name):
        base = label.rsplit("/", 1)[-1] if isinstance(label, str) else ""
        if "." in base and base.rsplit(".", 1)[-1]:
            return base.rsplit(".", 1)[-1].lower()
    return extension


def legacy_route(
    mime_type: str | None,
    extension: str | None,
    *,
    code_ext: str | None,
    reads_as_code_file: bool,
    is_code_file_record: bool = False,
) -> Dispatch | None:
    """The in-process parser a file goes to, or None when there is none.

    Whatever the dispatch routed before keeps its route. A type the extension decides (from
    *code_ext*, the extension with the path and the file name as fallback) is read as itself where the
    mime named nothing read before, and a package stored as text/plain is read as itself, not as
    text. What still has no route is matched in any case, with parameters and alias spellings.
    """
    winner = _ext_type(code_ext)
    if (
        winner is not None
        and winner.ext_wins
        and winner.route is not None
        and _new_type_wins(winner, mime_type, is_code_file_record=is_code_file_record)
    ):
        return Dispatch(winner.route, winner)
    main = _main_route(mime_type, extension, reads_as_code_file=reads_as_code_file)
    if main is not None:
        return main
    found = _widened_route(mime_type, extension)
    if found is None and _names_nothing(mime_type):
        # The name decides only where the mime says nothing about the bytes: the gate accepts a
        # file by its name, and a specific mime, readable or not, is never overruled by it.
        found = _widened_route(mime_type, code_ext)
    if found is None and not (reads_as_code_file or is_code_file_record) and (extra := extra_type(code_ext)) is not None:
        return Dispatch(Route.MD, extra)
    return found


def extra_type_of_text(dispatch: Dispatch | None, code_ext: str | None) -> FileType | None:
    """The build's own type a file read as text is tried as first, or None.

    A connector that goes by the extension stores such a file as text/plain. Its bytes then decide: a file its reader
    refuses stays text.
    """
    return extra_type(code_ext) if dispatch is not None and dispatch.route is Route.TXT else None


def read_tier(dispatch: Dispatch | None) -> Tier | None:
    """The parse tier of the in-process reader *dispatch* names (the code parser is light), or None for no reader.

    A type with no tier of its own (a Google Docs export) is read as its parsing format (docx), so it has that one's.
    """
    if dispatch is None:
        return None
    ft = dispatch.file_type
    if ft is None:
        return "light"
    return ft.tier or ft.mime_tier or format_tier(ft.format)


def format_tier(format_key: str | None) -> Tier | None:
    """The parse tier of the parsing service's reader for *format_key* (see `parse_format`), or None."""
    return _TIER_BY_FORMAT.get(format_key) if format_key else None


def kind_of_format(format_key: str | None) -> str | None:
    """The parse kind of the reader for *format_key* (see `parse_format`), or None for a format with no kind."""
    return _KIND_BY_FORMAT.get(format_key) if format_key else None


def read_kind(dispatch: Dispatch | None) -> str | None:
    """The parse kind of the in-process reader *dispatch* names (the code parser's is ``code``), or None.

    A type with no kind of its own (a Google export, Gmail) is read as its parsing format, so it has that one's.
    """
    if dispatch is None:
        return None
    ft = dispatch.file_type
    if ft is None:
        return "code"
    return ft.kind or ft.mime_kind or kind_of_format(ft.format)


def labels_route(
    extension: object, mime_type: object, *, file_path: object = None, record_name: object = None,
) -> Dispatch | None:
    """The in-process reader a record event's labels select, before the record handler has read the record (so no
    record type). The path and the name stand in for a missing extension, as they do for the reader."""
    mime = mime_type if isinstance(mime_type, str) and mime_type else "unknown"
    ext = extension if isinstance(extension, str) and extension else "unknown"
    code_ext = code_extension(ext, file_path, record_name)
    return legacy_route(mime, ext, code_ext=code_ext, reads_as_code_file=reads_as_source(mime, code_ext))


def _names_nothing(mime_type: object) -> bool:
    """Whether a mime says nothing about the bytes: absent, or a placeholder (`_UNNAMED_MIMES`)."""
    return mime_type is None or (isinstance(mime_type, str) and normalize_mime(mime_type) in _UNNAMED_MIMES)


GateRefusal = Literal["type", "disabled", "too_large"]


def _env_bytes(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    try:
        value = int(raw) if raw.strip() else default
    except ValueError:
        return default
    return value if value > 0 else default


# A .log or .cfg is indexed as at most this much decoded text (its head and tail), whatever reads
# it, so its embedding cost is bounded; one larger than the hard limit is not downloaded at all.
TEXT_LOG_MAX_BYTES: Final = _env_bytes("TEXT_LOG_MAX_BYTES", 256 * 1024)
TEXT_LOG_HARD_LIMIT_BYTES: Final = _env_bytes("TEXT_LOG_HARD_LIMIT_BYTES", 50 * 1024 * 1024)
# The smallest cap that holds the omission marker and a line at each end (checked against
# `capped_text.minimum_cap` in the tests).
TEXT_LOG_MIN_BYTES: Final = 1024
if TEXT_LOG_MAX_BYTES < TEXT_LOG_MIN_BYTES:
    raise ValueError(f"TEXT_LOG_MAX_BYTES ({TEXT_LOG_MAX_BYTES}) must be at least {TEXT_LOG_MIN_BYTES}")
if TEXT_LOG_MAX_BYTES > TEXT_LOG_HARD_LIMIT_BYTES:
    raise ValueError(
        f"TEXT_LOG_MAX_BYTES ({TEXT_LOG_MAX_BYTES}) must not exceed TEXT_LOG_HARD_LIMIT_BYTES "
        f"({TEXT_LOG_HARD_LIMIT_BYTES})"
    )


def classifies(record_name: object) -> bool:
    """Whether the LLM classifies a record's content: not for a .log/.cfg, whose cost is bounded
    to its embeddings."""
    name = record_name if isinstance(record_name, str) else ""
    extension = name.rsplit(".", 1)[-1] if "." in name else None
    held = inside_envelope(extension, name)  # a signed server.log.p7m is still a .log
    return not is_bounded_text(held[0] if held is not None else extension)


def is_bounded_text(extension: object) -> bool:
    """Whether a file with this extension (.log, .cfg) is held to the text size cap and limit,
    whichever reader reads it."""
    ft = _ext_type(extension)
    return ft is not None and ft.prep is Prep.CAPPED_TEXT


# Files `mimetypes` labels as a mail that are none: web archives and news articles. The mime names nothing on them, so
# their extension alone decides, and a connector's guess does not turn them into mails.
_NOT_MAIL_EXTENSIONS: Final = frozenset({"mht", "mhtml", "nws"})


@dataclass(frozen=True, slots=True)
class GateDecision:
    supported: bool
    judged_extension: object  # the extension the refusal is reported for
    file_type: FileType | None  # the type that decides how the file is read
    refusal: GateRefusal | None = None
    # The .log/.cfg extension the size limit applies under: the record's own, or its name's when
    # the record carries none. None for any other file.
    limited_as: str | None = None
    # The reader for a CODE_FILE accepted only as repository text: the dispatch reads its mime,
    # which the gate did not judge. None for anything else. It is the gate's judgement, not always
    # the reader the dispatch picks, so the dispatch uses it only where its own labels name none.
    route: Dispatch | None = None
    # The extension of the signed envelope the record is, when it is one: everything else here is about the file it
    # holds. The re-queue's scope is by this extension, the one that was refused before.
    envelope: str | None = None


def _envelope_extension(extension: object, record_name: object) -> str | None:
    """The record's extension (its own, else its name's) when that is a signed envelope's, lower case."""
    name = record_name if isinstance(record_name, str) else ""
    own = extension if isinstance(extension, str) and extension not in ("", "unknown") else name.rpartition(".")[2]
    wrapper = by_extension(own)
    return normalize_extension(own) if wrapper is not None and wrapper.envelope else None


def type_name(record_name: object) -> str:
    """*record_name* reduced to what decides its file type: ``file`` with its extension, and with what a signed envelope
    holds (``file.pdf.p7m``). A prompt for content a same-bytes copy shares sends this, so it names no record;
    ``classifies`` reads it as it reads the name."""
    name = record_name if isinstance(record_name, str) else ""
    extension = name.rsplit(".", 1)[-1] if "." in name else ""
    # Only a known file type is an extension: "St. Louis", "Release 2.4 plan" and "v1.2" end in no type.
    if _ext_type(extension) is None:
        return "file"
    extension = normalize_extension(extension)
    held = inside_envelope(extension, name)
    if held is not None and _ext_type(held[0]) is not None:
        return f"file.{held[0]}.{extension}"
    return f"file.{extension}"


def prompt_record_name(record_name: object, md5: object) -> str:
    """The name a classification prompt sends: the record's own only when no copy can share its content (no md5).

    A copy with the same content takes its twin's virtual record, summary point included, so that summary must not be
    written from one copy's name; ``type_name`` keeps what decides the type.
    """
    name = record_name if isinstance(record_name, str) else ""
    return name if md5 is None else type_name(name)


def inside_envelope(extension: object, record_name: object) -> tuple[str, str] | None:
    """The ``(extension, mime)`` of the file a signed envelope holds, or None when the labels name no envelope.

    What a .p7m holds is named by the rest of its name: ``contract.pdf.p7m`` holds a PDF, and so does an upload
    stored as ``contract.pdf`` with the extension ``p7m``. The record's own mime describes the envelope, so the held
    type's is given. A name that says nothing more answers ``("unknown", "unknown")``.
    """
    name = record_name if isinstance(record_name, str) else ""
    if _envelope_extension(extension, name) is None:
        return None
    while (ft := by_extension(name.rpartition(".")[2])) is not None and ft.envelope and "." in name:
        name = name.rpartition(".")[0]
    if "." not in name:
        return "unknown", "unknown"
    held_ext = normalize_extension(name.rpartition(".")[2])
    held = by_extension(held_ext)
    return held_ext, (held.canonical_mime if held is not None else None) or "unknown"


def gate_decision(
    *,
    mime: object,
    extension: object,
    record_name: str | None,
    is_code_file: bool,
    code_file_extension: str | None,
    file_path: object = None,
    size_bytes: object = None,
    disabled: frozenset[str] = frozenset(),
) -> GateDecision:
    """Whether the indexer reads a record's file, from what the record says about it.

    A FILE is taken by a mime or an extension of an indexable type. A CODE_FILE's mime is not
    trusted (repository walkers default it to text/plain), so it is judged on the extension of its
    name alone. A type in *disabled* (judged by the reader the dispatch picks), or a .log/.cfg
    larger than the hard limit (judged by its extension, whatever reads it), is refused before
    anything is downloaded. A signed envelope (.p7m) is judged as the file its name says it holds.
    """
    held = None if is_code_file else inside_envelope(extension, record_name)
    if held is not None:
        envelope = _envelope_extension(extension, record_name)
        if held[0] == "unknown":
            # shortcut: an envelope is read only when its name says what it holds; sniff the content after the
            # download if files named plain `x.p7m` turn out to be common.
            return GateDecision(False, envelope, None, "type", envelope=envelope)
        decision = gate_decision(
            mime=held[1], extension=held[0], record_name=None, is_code_file=False, code_file_extension=None,
            size_bytes=size_bytes, disabled=disabled,
        )
        return replace(decision, envelope=envelope)
    if not is_code_file and isinstance(mime, str) and normalize_mime(mime) == "message/rfc822":
        named = code_extension(extension, file_path, record_name)
        if isinstance(named, str) and normalize_extension(named) in _NOT_MAIL_EXTENSIONS:
            mime = "unknown"
    # The size rule follows the file's name when the record has no extension of its own (an
    # event may carry an empty one); the reader is the dispatch's, judged below.
    unlabelled = extension is None or extension in ("", "unknown")
    own_extension = extension  # what the dispatch reads; the guesses below only decide acceptance
    if (extension is None or extension == "unknown") and mime is not None and mime != "unknown":
        derived = extension_for_mime(mime)  # type: ignore[arg-type]
        if derived:
            extension = derived
    from_name = False
    if extension == "unknown" and mime != "text/gmail_content" and record_name and "." in record_name:
        extension = record_name.split(".")[-1]
        from_name = True

    if is_code_file:
        judged: object = code_file_extension
        by_ext = _ext_type(code_file_extension)
        supported = code_file_extension in REPO_CODE_EXTENSIONS or (
            by_ext is not None and by_ext.ext_indexable
        )
        decisive = by_ext
        route = None if by_ext is not None and by_ext.ext_indexable else Dispatch(Route.CODE, None)
    else:
        judged = extension
        route = None
        by_ext = _ext_type(extension)
        by_mime = _mime_type(mime)
        if by_mime is None and mime in GATE_MIMES:
            by_mime = _BY_MIME.get(normalize_mime(mime))  # type: ignore[arg-type]
        ext_ok = by_ext is not None and by_ext.ext_indexable
        if from_name and ext_ok and not by_ext.ext_wins and extension not in GATE_EXTENSIONS:
            # Acceptance by the name's extension: beyond the types the extension decides, the name is
            # matched as it always was.
            ext_ok = False
        supported = ext_ok or by_mime is not None
        # The refusals below are for the reader the dispatch will pick, from the dispatch's own inputs:
        # the extension guessed above from the hint or the name decides acceptance, never the reader.
        code_ext = code_extension(own_extension, file_path, record_name)
        dispatch = legacy_route(
            mime, own_extension, code_ext=code_ext,  # type: ignore[arg-type]
            reads_as_code_file=reads_as_source(mime, code_ext),
        )
        if dispatch is not None and dispatch.file_type is not None:
            decisive = dispatch.file_type
            supported = supported or decisive.to_markdown is not None
            extra = extra_type_of_text(dispatch, code_ext)
            if extra is not None and extra.key in disabled:
                decisive = extra
        elif dispatch is not None and dispatch.route is Route.CODE:
            # Read as source because one of its labels is a source type (`reads_as_source`): that
            # type is the reader, not the owner of the other label.
            decisive = next(
                (t for t in (_ext_type(code_ext), by_mime) if t is not None and t.route is Route.CODE), None
            )
        else:
            decisive = by_mime if by_mime is not None else (by_ext if ext_ok else None)
    limited_as = _limited_as(judged, record_name if unlabelled else None)
    if not supported:
        return GateDecision(False, judged, None, "type")
    if decisive is not None and decisive.key in disabled:
        return GateDecision(False, _reported_as(judged, decisive), decisive, "disabled")
    if limited_as is not None and isinstance(size_bytes, int) and size_bytes > TEXT_LOG_HARD_LIMIT_BYTES:
        return GateDecision(False, judged, decisive, "too_large", limited_as)
    return GateDecision(True, judged, decisive, None, limited_as, route)


def _reported_as(judged: object, file_type: FileType) -> str | None:
    """The extension a type turned off is refused under: the judged one when the type owns it, else
    the type's own (None for a type no extension names), since another label may have decided it."""
    if isinstance(judged, str) and normalize_extension(judged) in file_type.extensions:
        return judged
    return file_type.extensions[0] if file_type.extensions else None


def _limited_as(judged: object, record_name: str | None) -> str | None:
    if is_bounded_text(judged):
        return normalize_extension(judged)  # type: ignore[arg-type]
    if record_name is not None and not classifies(record_name):
        # `classifies` refuses exactly the names of a .log/.cfg.
        return normalize_extension(record_name.rsplit(".", 1)[-1])
    return None


FILE_TYPES_CONFIG_KEY: Final = "/services/file_types/config"


def disabled_from_env(value: str | None) -> dict[str, list[str]] | None:
    """``FILE_TYPES_DISABLED`` ("msg,rtf") as the setting it stands in for, or None when unset."""
    if not value:
        return None
    return {"disabled": [v.strip() for v in value.split(",") if v.strip()]}


def disabled_keys(config: object) -> frozenset[str]:
    """The registry keys a ``{"disabled": [...]}`` setting turns off; anything else turns off none."""
    values = config.get("disabled") if isinstance(config, dict) else None
    if not isinstance(values, (list, tuple)):
        return frozenset()
    keys = {ft.key for ft in FILE_TYPES} | EXTRA_TYPES.keys()
    return frozenset(v.lower() for v in values if isinstance(v, str) and v.lower() in keys)


_UNNAMED_MIMES: Final = frozenset({"", "text/plain", "application/octet-stream", "unknown", "application/unknown"})


def stored_mime_for_new_file(mime_type: str | None, name: str | None) -> str | None:
    """The mime a connector stores for a file it saves for the first time.

    A .log/.cfg/.eml sent as text/plain, octet-stream or nothing (a desktop stamp, a guess_type
    answer) gets its own mime, which the old text path never read, so its own reader reads it. Any
    other file keeps what its connector sent.
    """
    extension = name.rsplit(".", 1)[-1] if isinstance(name, str) and "." in name else None
    ft = _ext_type(extension)
    if ft is None or not ft.ext_wins or ft.wins_over_text_plain or ft.canonical_mime is None:
        return mime_type
    if _names_nothing(mime_type):
        return ft.canonical_mime
    return mime_type


def mime_to_store(incoming: str | None, name: str | None, stored: str | None, *, existing: bool) -> str | None:
    """The mime a save writes.

    A new file gets the new-file rule. A stored row keeps the mime its connector sends, as it always
    did, with two exceptions: a row already under its type's own mime keeps it when the connector
    sends text/plain or no mime again, and a .log/.cfg/.eml stored as text/plain keeps text/plain. So a
    row that was not indexed before keeps its mime, and only the re-queue migration brings it back.
    """
    own = stored_mime_for_new_file(incoming, name)
    if not existing:
        return own
    if stored is not None and own != incoming and stored == own:
        return stored
    if keeps_stored_mime(stored, own, name):
        return stored
    return incoming


def keeps_stored_mime(stored_mime: str | None, new_mime: str | None, name: str | None) -> bool:
    """Whether a re-synced file keeps the mime its row was stored under instead of *new_mime*.

    A .log/.cfg/.eml stored as text/plain before it had a mime of its own is read as text, as it always
    was; moving it to its own mime would re-index it onto another reader.
    """
    ft = _BY_MIME.get(normalize_mime(new_mime)) if isinstance(new_mime, str) else None
    extension = name.rsplit(".", 1)[-1] if isinstance(name, str) and "." in name else None
    return (
        stored_mime == "text/plain"
        and ft is not None
        and ft.ext_wins
        and not ft.wins_over_text_plain
        and _ext_type(extension) is ft
    )


def canonical_mime_for_new_extension(extension: str | None) -> str | None:
    """The mime to store for a type made indexable after the first registry, by its extension."""
    ft = _ext_type(extension)
    return ft.canonical_mime if ft is not None and ft.since > 1 else None


_OFFERED: Final = (FilterRole.OFFER, FilterRole.OFFER_LEGACY)


def filter_option_ids(*, repository: bool = False) -> tuple[str, ...]:
    """The extension filter's options: every offered type, then the exclude-only ones.

    ``repository`` adds the repository sources read as text, and leaves out the build's own types, which a repository's
    files are never read as.
    """
    offered = (*_OFFERED, FilterRole.OFFER_REPOSITORY) if repository else _OFFERED
    own = () if repository else EXTRA_TYPES
    read = (*_extensions(ft for ft in FILE_TYPES if ft.filter in offered), *own)
    return (*read, *(ext for ext in EXCLUDE_ONLY_EXTENSIONS if ext not in own))


def offered_extensions() -> frozenset[str]:
    return frozenset(_extensions(ft for ft in FILE_TYPES if ft.filter in _OFFERED))


def preview_extensions() -> frozenset[str]:
    return frozenset(_extensions(ft for ft in FILE_TYPES if ft.preview))


def node_upload_table() -> dict[str, str]:
    table: dict[str, str] = {}
    for ft in FILE_TYPES:
        if ft.upload:
            mime = ft.upload_mime or ft.canonical_mime
            if mime is None:
                raise ValueError(f"{ft.key} is in the upload table without a mime")
            for ext in ft.extensions:
                table[ext] = mime
    return dict(sorted(table.items()))


def node_indexable_extensions() -> tuple[str, ...]:
    return tuple(sorted(_extensions(
        ft for ft in FILE_TYPES if ft.ext_indexable and ft.upload and not ft.internal
    )))


def chat_attachment_types() -> tuple[FileType, ...]:
    """The types a chat message takes through this registry (``chat_max_bytes``), in registry order."""
    return tuple(ft for ft in FILE_TYPES if ft.chat_max_bytes and not ft.internal)


def chat_attachment_max_bytes() -> dict[str, int]:
    """Each mime spelling of a registry chat type, lower case, to that type's byte cap."""
    return {mime.lower(): ft.chat_max_bytes for ft in chat_attachment_types() for mime in ft.mimes if ft.chat_max_bytes}


# --------------------------------------------------------------------------- Node emit

NODE_GENERATED_PATH: Final = (
    Path(__file__).resolve().parents[3]
    / "nodejs/apps/src/modules/storage/mimetypes/file-types.generated.ts"
)


def node_chat_tables() -> dict[str, dict[str, object]]:
    """Node's chat-attachment tables: each mime spelling to its type's canonical mime, each extension to it, and each
    canonical mime to its byte cap."""
    types = chat_attachment_types()
    return {
        "CHAT_ATTACHMENT_MIME_TO_CANONICAL": {
            mime.lower(): ft.mimes[0] for ft in types for mime in ft.mimes
        },
        "CHAT_ATTACHMENT_EXTENSION_TO_MIME": {ext: ft.mimes[0] for ft in types for ext in ft.extensions},
        "CHAT_ATTACHMENT_MAX_BYTES": {ft.mimes[0]: ft.chat_max_bytes for ft in types},
    }


def node_tables() -> dict[str, object]:
    return _node_tables(node_upload_table(), node_indexable_extensions())


def _node_tables(upload: dict[str, str], indexable: tuple[str, ...]) -> dict[str, object]:
    return {
        "REGISTRY_VERSION": REGISTRY_VERSION,
        "UPLOAD_EXTENSION_TO_MIME": upload,
        "INDEXABLE_EXTENSIONS": list(indexable),
        **node_chat_tables(),
    }


def content_sha256(tables: dict[str, object]) -> str:
    canonical = json.dumps(tables, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _ts_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z_$][\w$]*", key) else f"'{key}'"


def _ts_property(key: str, value: str | int) -> str:
    """One property as prettier (printWidth 80) lays it out: a long one breaks after a key of 5+."""
    literal = str(value) if isinstance(value, int) else f"'{value}'"
    line = f"  {key}: {literal},"
    if len(line) <= 80 or len(key) < 5 or isinstance(value, int):
        return line
    return f"  {key}:\n    {literal},"


def render_node() -> str:
    upload, indexable = node_upload_table(), node_indexable_extensions()
    tables = _node_tables(upload, indexable)
    lines = [
        "// Generated from backend/python/app/config/file_types.py. Do not edit by hand:",
        "// run `python -m app.config.file_types --emit node` from backend/python.",
        "",
        f"export const REGISTRY_VERSION = {REGISTRY_VERSION};",
        "",
        "export const UPLOAD_EXTENSION_TO_MIME: Readonly<Record<string, string>> = {",
        *(_ts_property(_ts_key(ext), mime) for ext, mime in upload.items()),
        "};",
        "",
        "export const INDEXABLE_EXTENSIONS: readonly string[] = [",
        *(f"  '{ext}'," for ext in indexable),
        "];",
        "",
        *_ts_chat_tables(),
        "export const CONTENT_SHA256 =",
        f"  '{content_sha256(tables)}';",
        "",
    ]
    return "\n".join(lines)


def _ts_chat_tables() -> list[str]:
    chat = node_chat_tables()
    lines = ["// Chat attachments: the types a chat message takes through this registry (`chat_max_bytes`)."]
    for name, value_type in (
        ("CHAT_ATTACHMENT_MIME_TO_CANONICAL", "string"),
        ("CHAT_ATTACHMENT_EXTENSION_TO_MIME", "string"),
        ("CHAT_ATTACHMENT_MAX_BYTES", "number"),
    ):
        declaration = f"export const {name}: Readonly<Record<string, {value_type}>> = {{"
        if len(declaration) > 80:
            declaration = f"export const {name}: Readonly<\n  Record<string, {value_type}>\n> = {{"
        lines += [
            declaration,
            *(_ts_property(_ts_key(key), value) for key, value in chat[name].items()),  # type: ignore[arg-type]
            "};",
            "",
        ]
    return lines


def _main(argv: list[str]) -> int:
    if argv != ["--emit", "node"]:
        _ = sys.stderr.write("usage: python -m app.config.file_types --emit node\n")
        return 2
    _ = NODE_GENERATED_PATH.write_text(render_node())
    _ = sys.stdout.write(f"wrote {NODE_GENERATED_PATH}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
